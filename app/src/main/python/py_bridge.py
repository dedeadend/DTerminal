import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile


PYPI_JSON_URL = "https://pypi.org/pypi/{name}/json"
NETWORK_TIMEOUT_SECONDS = 30
MAX_WHEEL_SIZE = 250 * 1024 * 1024
MAX_UNPACKED_WHEEL_SIZE = 500 * 1024 * 1024


class AndroidStdoutRedirector:

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, kotlin_listener):
        self.listener = kotlin_listener
        self.buffer = ""

    def write(self, text):
        if not text:
            return 0
        if not isinstance(text, str):
            text = str(text)

        self.buffer += text
        if "\n" in self.buffer:
            lines = self.buffer.split("\n")
            self.buffer = lines.pop()
            for line in lines:
                self.listener.onStdout(line + "\n")
        return len(text)

    def flush(self):
        if self.buffer:
            self.listener.onStdout(self.buffer)
            self.buffer = ""

    def isatty(self):
        return False

    def writable(self):
        return True


class DummyStdin:

    def readline(self, *args, **kwargs):
        return "\n"

    def read(self, *args, **kwargs):
        return ""

    def isatty(self):
        return False


def _database_path(packages_dir):
    return os.path.join(packages_dir, "installed_packages.json")


def get_installed_db(packages_dir):
    db_path = _database_path(packages_dir)
    if not os.path.isfile(db_path):
        return {}

    try:
        with open(db_path, "r", encoding="utf-8") as file:
            data = json.load(file)
        if not isinstance(data, dict):
            return {}

        normalized = {}
        for key, value in data.items():
            if not isinstance(key, str):
                continue
            package_key = _canonicalize_name(key)
            if package_key and package_key not in normalized:
                normalized[package_key] = value
        return normalized
    except (OSError, ValueError, TypeError):
        return {}


def save_installed_db(packages_dir, db):
    try:
        os.makedirs(packages_dir, exist_ok=True)
        db_path = _database_path(packages_dir)
        fd, temp_path = tempfile.mkstemp(
            prefix=".installed-packages-", suffix=".tmp", dir=packages_dir
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(db, file, ensure_ascii=False, indent=4, sort_keys=True)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, db_path)
        except Exception:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise
        return True
    except (OSError, TypeError, ValueError):
        return False


def _canonicalize_name(name):
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def _parse_package_name(requirement):
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", str(requirement))
    if not match:
        return ""
    return _canonicalize_name(match.group(1))


def _has_unsupported_requirement_suffix(requirement):
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", str(requirement))
    return bool(match and str(requirement)[match.end():].strip())


def _safe_relative_path(path):
    if not isinstance(path, str) or not path:
        return None
    normalized = path.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        return None
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return "/".join(parts)


def _safe_join(root, relative_path):
    safe_path = _safe_relative_path(relative_path)
    if safe_path is None:
        raise ValueError("Unsafe relative path")
    root_abs = os.path.abspath(root)
    destination = os.path.abspath(os.path.join(root_abs, *safe_path.split("/")))
    if os.path.commonpath((root_abs, destination)) != root_abs:
        raise ValueError("Path escapes package directory")

    current = root_abs
    root_real = os.path.realpath(root_abs)
    for component in safe_path.split("/")[:-1]:
        current = os.path.join(current, component)
        if os.path.islink(current):
            raise ValueError("Symlinked parent directory is not allowed")
        resolved = os.path.realpath(current)
        if os.path.commonpath((root_real, resolved)) != root_real:
            raise ValueError("Path escapes package directory through a symlink")
    return destination


def _files_below(packages_dir, top_level_item):
    item = _safe_relative_path(top_level_item)
    if item is None or "/" in item:
        return set()

    base_path = _safe_join(packages_dir, item)
    if not os.path.lexists(base_path):
        return set()
    if os.path.islink(base_path) or not os.path.isdir(base_path):
        return {item}

    result = set()
    for current_root, dirnames, filenames in os.walk(base_path, followlinks=False):
        for dirname in list(dirnames):
            full_path = os.path.join(current_root, dirname)
            if os.path.islink(full_path):
                dirnames.remove(dirname)
                result.add(os.path.relpath(full_path, packages_dir).replace(os.sep, "/"))
        for filename in filenames:
            full_path = os.path.join(current_root, filename)
            result.add(os.path.relpath(full_path, packages_dir).replace(os.sep, "/"))
    return {path for path in result if _safe_relative_path(path) is not None}


def _record_files(packages_dir, record):
    if isinstance(record, dict):
        values = record.get("files", [])
        if not isinstance(values, list):
            return set()
        return {
            safe_path
            for value in values
            if (safe_path := _safe_relative_path(value)) is not None
        }

    if isinstance(record, (list, tuple, set)):
        result = set()
        for item in record:
            result.update(_files_below(packages_dir, item))
        return result
    return set()


def _record_version(record):
    if isinstance(record, dict):
        version = record.get("version")
        return str(version).strip() if version else None
    return None


def _read_version_from_metadata(metadata_path):
    name = None
    version = None
    try:
        with open(metadata_path, "r", encoding="utf-8", errors="replace") as file:
            for line in file:
                if not line.strip():
                    break
                key, separator, value = line.partition(":")
                if not separator:
                    continue
                if key.lower() == "name":
                    name = _canonicalize_name(value.strip())
                elif key.lower() == "version":
                    version = value.strip()
    except OSError:
        return None, None
    return name, version


def _find_installed_version(packages_dir, package_name, record):
    stored_version = _record_version(record)
    if stored_version:
        return stored_version

    files = _record_files(packages_dir, record)
    candidate_roots = set()
    for relative_path in files:
        parts = relative_path.split("/")
        for index, part in enumerate(parts):
            if part.endswith(".dist-info"):
                candidate_roots.add("/".join(parts[: index + 1]))

    for root in sorted(candidate_roots):
        metadata_path = os.path.join(_safe_join(packages_dir, root), "METADATA")
        name, version = _read_version_from_metadata(metadata_path)
        if name == package_name and version:
            return version
    return None


def _fallback_version_key(version):
    value = str(version).strip().lower()
    local = None
    if "+" in value:
        value, local = value.split("+", 1)

    epoch = 0
    if "!" in value:
        epoch_text, value = value.split("!", 1)
        if not epoch_text.isdigit():
            raise ValueError("Invalid version epoch")
        epoch = int(epoch_text)

    match = re.match(r"^v?(\d+(?:\.\d+)*)(.*)$", value)
    if not match:
        raise ValueError("Unrecognized version")
    release = [int(part) for part in match.group(1).split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    suffix = match.group(2)

    pre_match = re.search(
        r"(?:^|[-_.])(alpha|a|beta|b|preview|pre|c|rc)[-_.]?(\d*)",
        suffix,
    )
    dev_match = re.search(r"(?:^|[-_.])dev[-_.]?(\d*)", suffix)
    post_match = re.search(
        r"(?:^|[-_.])(?:post|rev|r)[-_.]?(\d*)", suffix
    )
    if post_match is None:
        # PEP 440 also accepts a hyphen followed by a post-release number.
        post_match = re.match(r"^-(\d+)$", suffix)

    if suffix and not (pre_match or dev_match or post_match):
        raise ValueError("Unrecognized version suffix")

    if pre_match:
        pre_rank = {
            "alpha": 0, "a": 0,
            "beta": 1, "b": 1,
            "preview": 2, "pre": 2, "c": 2, "rc": 2,
        }[pre_match.group(1)]
        dev_number = int(dev_match.group(1) or 0) if dev_match else None
        pre_key = (0, pre_rank, int(pre_match.group(2) or 0),
                   0 if dev_match else 1, dev_number or 0)
    elif dev_match and not post_match:
        pre_key = (-1, int(dev_match.group(1) or 0))
    else:
        pre_key = (1,)

    if post_match:
        post_number = int(post_match.group(1) or 0)
        post_key = (1, post_number, 0 if dev_match else 1,
                    int(dev_match.group(1) or 0) if dev_match else 0)
    else:
        post_key = (0,)

    if local is None:
        local_key = (0,)
    else:
        local_parts = []
        for part in re.split(r"[-_.]+", local):
            if part.isdigit():
                local_parts.append((0, int(part)))
            else:
                local_parts.append((1, part))
        local_key = (1, tuple(local_parts))

    return epoch, tuple(release), pre_key, post_key, local_key


def _compare_versions(candidate, installed):
    if str(candidate).strip() == str(installed).strip():
        return 0
    try:
        try:
            from packaging.version import Version
            new_version = Version(str(candidate))
            old_version = Version(str(installed))
        except ImportError:
            new_version = old_version = None
        if new_version is not None:
            return (new_version > old_version) - (new_version < old_version)
    except Exception:
        pass

    try:
        new_key = _fallback_version_key(candidate)
        old_key = _fallback_version_key(installed)
        return (new_key > old_key) - (new_key < old_key)
    except (TypeError, ValueError):
        return None



def _fetch_pypi_metadata(package_name):
    url = PYPI_JSON_URL.format(name=urllib.parse.quote(package_name, safe=""))
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "DTerminal-Python-Package-Manager/1.0"},
    )
    with urllib.request.urlopen(request, timeout=NETWORK_TIMEOUT_SECONDS) as response:
        payload = response.read()
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("info"), dict):
        raise ValueError("PyPI returned invalid package metadata")
    return data


def _select_pure_python_wheel(metadata):
    candidates = []
    for wheel in metadata.get("urls", []):
        filename = wheel.get("filename", "")
        if (
            wheel.get("packagetype") == "bdist_wheel"
            and filename.endswith(".whl")
            and "none-any.whl" in filename
            and not wheel.get("yanked", False)
        ):
            candidates.append(wheel)

    if not candidates:
        return None

    candidates.sort(
        key=lambda item: (
            0 if re.search(r"-py3-none-any\.whl$", item.get("filename", "")) else 1,
            item.get("filename", ""),
        )
    )
    return candidates[0]


def _download_file(url, destination, expected_sha256=None):
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        raise ValueError("Refusing to download a wheel from a non-HTTPS URL")

    digest = hashlib.sha256()
    total_bytes = 0
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "DTerminal-Python-Package-Manager/1.0"},
    )
    with urllib.request.urlopen(request, timeout=NETWORK_TIMEOUT_SECONDS) as response:
        with open(destination, "wb") as output:
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_WHEEL_SIZE:
                    raise ValueError("Wheel exceeds the maximum allowed download size")
                digest.update(chunk)
                output.write(chunk)

    if expected_sha256 and digest.hexdigest().lower() != expected_sha256.lower():
        raise ValueError("Downloaded wheel failed its SHA-256 integrity check")


def _extract_wheel_safely(wheel_path, extraction_dir):
    declared_unpacked = 0
    actual_unpacked = 0
    with zipfile.ZipFile(wheel_path, "r") as wheel_file:
        for member in wheel_file.infolist():
            normalized = member.filename.replace("\\", "/")
            if normalized.endswith("/"):
                normalized = normalized[:-1]
            relative_path = _safe_relative_path(normalized)
            if relative_path is None:
                raise ValueError("Invalid path inside downloaded wheel")

            mode = (member.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ValueError("Symbolic links are not allowed inside wheels")
            if member.flag_bits & 0x1:
                raise ValueError("Encrypted wheel members are not supported")

            declared_unpacked += member.file_size
            if declared_unpacked > MAX_UNPACKED_WHEEL_SIZE:
                raise ValueError("Wheel exceeds the maximum allowed extracted size")

            destination = _safe_join(extraction_dir, relative_path)
            if member.is_dir():
                os.makedirs(destination, exist_ok=True)
                continue

            os.makedirs(os.path.dirname(destination), exist_ok=True)
            with wheel_file.open(member, "r") as source, open(destination, "wb") as output:
                while True:
                    chunk = source.read(64 * 1024)
                    if not chunk:
                        break
                    actual_unpacked += len(chunk)
                    if actual_unpacked > MAX_UNPACKED_WHEEL_SIZE:
                        raise ValueError(
                            "Wheel exceeds the maximum allowed extracted size"
                        )
                    output.write(chunk)

    _relocate_wheel_data(extraction_dir)
    return _collect_installed_files(extraction_dir)


def _relocate_wheel_data(extraction_dir):
    for entry in list(os.listdir(extraction_dir)):
        if not entry.endswith(".data"):
            continue
        data_root = os.path.join(extraction_dir, entry)
        if not os.path.isdir(data_root) or os.path.islink(data_root):
            continue

        schemes = {
            "purelib": "",
            "platlib": "",
            "data": "",
            "scripts": "bin",
            "headers": "include",
        }
        for scheme, target_prefix in schemes.items():
            source_root = os.path.join(data_root, scheme)
            if not os.path.isdir(source_root):
                continue
            for current_root, _dirnames, filenames in os.walk(source_root):
                relative_root = os.path.relpath(current_root, source_root)
                target_parts = [extraction_dir]
                if target_prefix:
                    target_parts.append(target_prefix)
                if relative_root != ".":
                    target_parts.append(relative_root)
                target_root = os.path.join(*target_parts)
                os.makedirs(target_root, exist_ok=True)
                for filename in filenames:
                    source_path = os.path.join(current_root, filename)
                    target_path = os.path.join(target_root, filename)
                    if os.path.lexists(target_path):
                        raise ValueError(
                            "Wheel contains conflicting files after .data relocation"
                        )
                    shutil.move(source_path, target_path)

        shutil.rmtree(data_root, ignore_errors=True)


def _collect_installed_files(root):
    files = set()
    for current_root, dirnames, filenames in os.walk(root, followlinks=False):
        for dirname in list(dirnames):
            full_path = os.path.join(current_root, dirname)
            if os.path.islink(full_path):
                dirnames.remove(dirname)
                relative = os.path.relpath(full_path, root).replace(os.sep, "/")
                safe_path = _safe_relative_path(relative)
                if safe_path:
                    files.add(safe_path)
        for filename in filenames:
            full_path = os.path.join(current_root, filename)
            relative = os.path.relpath(full_path, root).replace(os.sep, "/")
            safe_path = _safe_relative_path(relative)
            if safe_path:
                files.add(safe_path)
    return files


def _validate_wheel_metadata(extraction_dir, expected_name, expected_version):
    metadata_files = []
    for current_root, _dirnames, filenames in os.walk(extraction_dir):
        if "METADATA" in filenames and current_root.endswith(".dist-info"):
            metadata_files.append(os.path.join(current_root, "METADATA"))

    if len(metadata_files) != 1:
        raise ValueError("Wheel must contain exactly one .dist-info/METADATA file")

    actual_name, actual_version = _read_version_from_metadata(metadata_files[0])
    if actual_name != expected_name or not actual_version:
        raise ValueError("Wheel distribution name does not match the PyPI package")
    comparison = _compare_versions(actual_version, expected_version)
    if comparison != 0:
        raise ValueError(
            "Wheel version does not match PyPI metadata "
            f"({actual_version} != {expected_version})"
        )


def _migrate_legacy_records(packages_dir, db):
    for package_name, record in list(db.items()):
        if isinstance(record, dict):
            continue
        version = _find_installed_version(packages_dir, package_name, record)
        files = sorted(_record_files(packages_dir, record))
        db[package_name] = {"version": version, "files": files}


def _other_packages_files(packages_dir, db, excluded_package):
    files = set()
    for name, record in db.items():
        if name != excluded_package:
            files.update(_record_files(packages_dir, record))
    return files


def _install_staged_package(
    clean_name, version, extraction_dir, packages_dir, db, staging_dir
):
    new_files = _collect_installed_files(extraction_dir)
    if not new_files:
        raise ValueError("Downloaded wheel does not contain installable files")

    _migrate_legacy_records(packages_dir, db)
    old_record = db.get(clean_name, [])
    old_files = _record_files(packages_dir, old_record)
    other_files = _other_packages_files(packages_dir, db, clean_name)
    conflicts = sorted(new_files.intersection(other_files))
    if conflicts:
        preview = ", ".join(conflicts[:3])
        raise ValueError(
            "Package file conflict with another installed package: " + preview
        )

    old_files_to_remove = old_files - other_files
    files_to_touch = old_files_to_remove.union(new_files)

    backup_dir = os.path.join(staging_dir, "backup")
    os.makedirs(backup_dir, exist_ok=True)
    backed_up = []
    installed = []

    try:
        for relative_path in sorted(files_to_touch):
            destination = _safe_join(packages_dir, relative_path)
            if os.path.lexists(destination):
                if os.path.isdir(destination) and not os.path.islink(destination):
                    raise ValueError(
                        "A directory conflicts with a wheel file: " + relative_path
                    )
                backup_path = _safe_join(backup_dir, relative_path)
                os.makedirs(os.path.dirname(backup_path), exist_ok=True)
                os.replace(destination, backup_path)
                backed_up.append(relative_path)

            if relative_path in new_files:
                staged_path = _safe_join(extraction_dir, relative_path)
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                os.replace(staged_path, destination)
                installed.append(relative_path)

        db[clean_name] = {
            "version": str(version),
            "files": sorted(new_files),
        }
        if not save_installed_db(packages_dir, db):
            raise OSError("Could not save installed package database")

    except Exception:
        for relative_path in reversed(installed):
            destination = _safe_join(packages_dir, relative_path)
            if os.path.lexists(destination):
                _remove_path(destination)
        for relative_path in reversed(backed_up):
            backup_path = _safe_join(backup_dir, relative_path)
            destination = _safe_join(packages_dir, relative_path)
            if os.path.lexists(backup_path):
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                os.replace(backup_path, destination)
        raise

    for relative_path in old_files_to_remove - new_files:
        try:
            _remove_empty_parent_directories(packages_dir, relative_path)
        except (OSError, ValueError):
            pass


def _remove_path(path):
    if not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.remove(path)


def _remove_empty_parent_directories(packages_dir, relative_path):
    current = os.path.dirname(_safe_join(packages_dir, relative_path))
    root = os.path.abspath(packages_dir)
    while current != root and os.path.commonpath((root, current)) == root:
        try:
            os.rmdir(current)
        except OSError:
            break
        current = os.path.dirname(current)


def _dependency_name(requirement):
    requirement = str(requirement).strip()
    if not requirement:
        return None

    try:
        from packaging.requirements import Requirement
        parsed = Requirement(requirement)
        if parsed.marker is not None and not parsed.marker.evaluate():
            return None
        return _canonicalize_name(parsed.name)
    except ImportError:
        if ";" in requirement:
            return None
        return _parse_package_name(requirement)
    except Exception:
        return None


def safe_network_download_and_install(
    package_name, packages_dir, upgrade=False, _visited=None
):
    clean_name = _parse_package_name(package_name)
    if not clean_name:
        print(f"[pip] Error: Invalid package name: {package_name!r}")
        return False
    if _has_unsupported_requirement_suffix(package_name):
        print(
            "[pip] Version pins and extras are not supported; "
            "provide a package name without operators or brackets."
        )
        return False

    os.makedirs(packages_dir, exist_ok=True)
    db = get_installed_db(packages_dir)
    is_installed = clean_name in db

    if is_installed and not upgrade:
        print(f"[pip] Requirement already satisfied: {clean_name}")
        return True

    if _visited is None:
        _visited = set()
    if clean_name in _visited:
        return True
    _visited.add(clean_name)

    action = "Updating" if is_installed else "Installing"
    print(f"[pip] Checking latest version of '{clean_name}' on PyPI...")

    try:
        metadata = _fetch_pypi_metadata(clean_name)
        info = metadata.get("info", {})
        latest_version = str(info.get("version") or "").strip()
        if not latest_version:
            raise ValueError("PyPI metadata does not contain a package version")

        installed_version = (
            _find_installed_version(packages_dir, clean_name, db.get(clean_name))
            if is_installed
            else None
        )

        if is_installed and upgrade and installed_version:
            comparison = _compare_versions(latest_version, installed_version)
            if comparison == 0:
                print(
                    f"[pip] '{clean_name}' is already up to date ({installed_version}); "
                    "no download needed."
                )
                return True
            if comparison is not None and comparison < 0:
                print(
                    f"[pip] Installed version {installed_version} of '{clean_name}' "
                    f"is newer than PyPI ({latest_version}); skipping downgrade."
                )
                return True
            if comparison is None:
                print(
                    f"[pip] Warning: Could not compare versions "
                    f"'{installed_version}' and '{latest_version}'; checking the update."
                )
        elif is_installed and upgrade:
            print(
                f"[pip] Installed version of '{clean_name}' is unknown; "
                "a one-time update check requires downloading the wheel."
            )

        wheel = _select_pure_python_wheel(metadata)
        if not wheel:
            print(
                f"[pip] Error: No non-yanked pure-Python (none-any) wheel "
                f"was found for '{clean_name}'."
            )
            return False

        filename = wheel.get("filename")
        wheel_url = wheel.get("url")
        if not filename or not wheel_url or os.path.basename(filename) != filename:
            raise ValueError("PyPI returned an invalid wheel filename or URL")

        staging_dir = tempfile.mkdtemp(prefix=".pip-install-", dir=packages_dir)
        try:
            wheel_path = os.path.join(staging_dir, filename)
            extracted_dir = os.path.join(staging_dir, "extracted")
            os.makedirs(extracted_dir, exist_ok=True)

            print(f"[pip] {action} '{clean_name}' ({latest_version}) using {filename}...")
            expected_hash = (wheel.get("digests") or {}).get("sha256")
            _download_file(wheel_url, wheel_path, expected_sha256=expected_hash)
            _extract_wheel_safely(wheel_path, extracted_dir)
            _validate_wheel_metadata(extracted_dir, clean_name, latest_version)
            _install_staged_package(
                clean_name,
                latest_version,
                extracted_dir,
                packages_dir,
                db,
                staging_dir,
            )
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

        result_action = "Updated" if is_installed else "Installed"
        print(f"[pip] Successfully {result_action.lower()} '{clean_name}' ({latest_version})!")

        dependencies_ok = True
        for requirement in info.get("requires_dist") or []:
            dependency_name = _dependency_name(requirement)
            if not dependency_name or dependency_name == clean_name:
                continue
            if not safe_network_download_and_install(
                dependency_name, packages_dir, _visited=_visited
            ):
                dependencies_ok = False
                print(
                    f"[pip] Warning: Dependency '{dependency_name}' "
                    f"for '{clean_name}' could not be installed."
                )
        return dependencies_ok

    except urllib.error.HTTPError as error:
        if error.code == 404:
            print(f"[pip] Error: Package '{clean_name}' was not found on PyPI.")
        else:
            print(f"[pip] PyPI request failed for '{clean_name}': HTTP {error.code}")
        return False
    except Exception as error:
        print(
            f"[pip] Connection or installation failed for '{clean_name}': {error}"
        )
        return False


def safe_update(packages_dir, package_name=None):
    db = get_installed_db(packages_dir)

    if package_name:
        clean_name = _parse_package_name(package_name)
        if _has_unsupported_requirement_suffix(package_name):
            print(
                "[pip] Version pins and extras are not supported for update; "
                "provide only the package name."
            )
            return False
        if not clean_name or clean_name not in db:
            print(
                f"[pip] Error: '{clean_name or package_name}' is not installed. "
                f"Run 'pip install {clean_name or package_name}' first."
            )
            return False
        packages_to_update = [clean_name]
    else:
        packages_to_update = sorted(db.keys())

    if not packages_to_update:
        print("[pip] No user-installed packages to update.")
        return True

    print(f"[pip] Checking updates for {len(packages_to_update)} package(s)...")
    all_succeeded = True
    for name in packages_to_update:
        if not safe_network_download_and_install(name, packages_dir, upgrade=True):
            all_succeeded = False

    if all_succeeded:
        print("[pip] Update check completed successfully.")
    else:
        print(
            "[pip] Update check completed with errors. "
            "Packages that failed were left unchanged."
        )
    return all_succeeded


def safe_uninstall(package_name, packages_dir):
    clean_name = _parse_package_name(package_name)
    db = get_installed_db(packages_dir)
    if not clean_name or clean_name not in db:
        print(f"[pip] Skipping {clean_name or package_name} as it is not installed.")
        return False

    print(f"[pip] Uninstalling '{clean_name}'...")
    old_db = copy.deepcopy(db)
    _migrate_legacy_records(packages_dir, db)
    own_files = _record_files(packages_dir, db[clean_name])
    shared_files = _other_packages_files(packages_dir, db, clean_name)
    removable_files = sorted(own_files - shared_files)

    staging_dir = tempfile.mkdtemp(prefix=".pip-uninstall-", dir=packages_dir)
    backup_dir = os.path.join(staging_dir, "backup")
    os.makedirs(backup_dir, exist_ok=True)
    backed_up = []

    try:
        for relative_path in removable_files:
            source_path = _safe_join(packages_dir, relative_path)
            if not os.path.lexists(source_path):
                continue
            backup_path = _safe_join(backup_dir, relative_path)
            os.makedirs(os.path.dirname(backup_path), exist_ok=True)
            os.replace(source_path, backup_path)
            backed_up.append(relative_path)

        del db[clean_name]
        if not save_installed_db(packages_dir, db):
            raise OSError("Could not save installed package database")

        for relative_path in removable_files:
            _remove_empty_parent_directories(packages_dir, relative_path)

        print(f"[pip] Successfully uninstalled '{clean_name}'!")
        if own_files.intersection(shared_files):
            print(
                "[pip] Shared files used by another package were kept in place."
            )
        return True

    except Exception as error:
        db.clear()
        db.update(old_db)
        for relative_path in reversed(backed_up):
            backup_path = _safe_join(backup_dir, relative_path)
            destination = _safe_join(packages_dir, relative_path)
            if os.path.lexists(backup_path):
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                os.replace(backup_path, destination)
        print(f"[pip] Uninstall failed for '{clean_name}': {error}")
        return False
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def safe_list(packages_dir):
    db = get_installed_db(packages_dir)
    if not db:
        print("No user packages installed.")
        return True

    print("===== Packages =====")
    for package in sorted(db.keys()):
        version = _find_installed_version(packages_dir, package, db[package])
        if version:
            print(f"{package} ({version})")
        else:
            print(package)
    return True


def _command_argument(stripped_line, command_prefix):
    try:
        arguments = shlex.split(stripped_line[len(command_prefix):].strip())
    except ValueError as error:
        print(f"[pip] Invalid command syntax: {error}")
        return None
    if len(arguments) != 1:
        print(f"[pip] Usage: {command_prefix}<package>")
        return None
    return arguments[0]


def execute_smart_block(text_block, kotlin_listener, cache_dir_path):
    custom_packages_dir = os.path.join(cache_dir_path, "user_python_packages")
    os.makedirs(custom_packages_dir, exist_ok=True)

    if custom_packages_dir not in sys.path:
        sys.path.append(custom_packages_dir)

    old_stdout = sys.stdout
    old_stderr = sys.stderr
    old_stdin = sys.stdin

    redirector = AndroidStdoutRedirector(kotlin_listener)
    sys.stdout = redirector
    sys.stderr = redirector
    sys.stdin = DummyStdin()

    globals_dict = {"__name__": "__main__"}
    current_python_chunk = []

    def run_pending_python():
        nonlocal current_python_chunk
        if current_python_chunk:
            source_code = "\n".join(current_python_chunk)
            current_python_chunk = []
            exec(source_code, globals_dict)

    try:
        for line in text_block.splitlines():
            stripped = line.strip()

            if not stripped:
                current_python_chunk.append(line)
                continue

            if stripped == "pip list":
                run_pending_python()
                safe_list(custom_packages_dir)

            elif stripped.startswith("pip install "):
                run_pending_python()
                target_package = _command_argument(stripped, "pip install ")
                if target_package:
                    safe_network_download_and_install(target_package, custom_packages_dir)

            elif stripped == "pip update" or stripped.startswith("pip update "):
                run_pending_python()
                if stripped == "pip update":
                    safe_update(custom_packages_dir)
                else:
                    target_package = _command_argument(stripped, "pip update ")
                    if target_package:
                        safe_update(custom_packages_dir, target_package)

            elif stripped.startswith("pip uninstall "):
                run_pending_python()
                target_package = _command_argument(stripped, "pip uninstall ")
                if target_package:
                    safe_uninstall(target_package, custom_packages_dir)

            elif stripped.startswith("python "):
                run_pending_python()
                try:
                    command_parts = shlex.split(line)
                except ValueError:
                    command_parts = line.split()

                if len(command_parts) > 1:
                    file_path = command_parts[1]
                    old_argv = sys.argv
                    old_file = globals_dict.get("__file__")
                    sys.argv = command_parts[1:]
                    globals_dict["__file__"] = file_path
                    try:
                        with open(file_path, "r", encoding="utf-8") as file:
                            exec(file.read(), globals_dict)
                    finally:
                        sys.argv = old_argv
                        if old_file is None:
                            globals_dict.pop("__file__", None)
                        else:
                            globals_dict["__file__"] = old_file
            else:
                current_python_chunk.append(line)

        run_pending_python()

    except Exception:
        traceback.print_exc(file=sys.stdout)
    finally:
        try:
            redirector.flush()
        except Exception:
            pass
        sys.stdout = old_stdout
        sys.stderr = old_stderr
        sys.stdin = old_stdin
