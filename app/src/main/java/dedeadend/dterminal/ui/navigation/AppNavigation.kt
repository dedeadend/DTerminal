package dedeadend.dterminal.ui.navigation

import androidx.compose.animation.core.tween
import androidx.compose.animation.slideInHorizontally
import androidx.compose.animation.slideOutHorizontally
import androidx.compose.runtime.Composable
import androidx.hilt.lifecycle.viewmodel.compose.hiltViewModel
import androidx.navigation.NavHostController
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import dedeadend.dterminal.ui.history.History
import dedeadend.dterminal.ui.script.Script
import dedeadend.dterminal.ui.terminal.Terminal

private const val TRANSITION_DURATION = 500

private fun destinationPosition(route: String?): Int = when (route) {
    AppDestinations.Scripts.name -> -1
    AppDestinations.TERMINAL.name -> 0
    AppDestinations.HISTORY.name -> 1
    else -> 0
}

@Composable
fun AppNavigation(
    navController: NavHostController,
    appViewModel: AppViewModel = hiltViewModel()
) {
    NavHost(
        navController = navController,
        startDestination = AppDestinations.TERMINAL.name,
        enterTransition = {
            val movingRight = destinationPosition(targetState.destination.route) >
                    destinationPosition(initialState.destination.route)
            slideInHorizontally(
                animationSpec = tween(TRANSITION_DURATION),
                initialOffsetX = { fullWidth ->
                    if (movingRight) fullWidth else -fullWidth
                }
            )
        },
        exitTransition = {
            val movingRight = destinationPosition(targetState.destination.route) >
                    destinationPosition(initialState.destination.route)
            slideOutHorizontally(
                animationSpec = tween(TRANSITION_DURATION),
                targetOffsetX = { fullWidth ->
                    if (movingRight) -fullWidth else fullWidth
                }
            )
        },
        popEnterTransition = {
            val movingRight = destinationPosition(targetState.destination.route) >
                    destinationPosition(initialState.destination.route)
            slideInHorizontally(
                animationSpec = tween(TRANSITION_DURATION),
                initialOffsetX = { fullWidth ->
                    if (movingRight) fullWidth else -fullWidth
                }
            )
        },
        popExitTransition = {
            val movingRight = destinationPosition(targetState.destination.route) >
                    destinationPosition(initialState.destination.route)
            slideOutHorizontally(
                animationSpec = tween(TRANSITION_DURATION),
                targetOffsetX = { fullWidth ->
                    if (movingRight) -fullWidth else fullWidth
                }
            )
        },
        predictivePopEnterTransition = { _ ->
            val movingRight = destinationPosition(targetState.destination.route) >
                    destinationPosition(initialState.destination.route)
            slideInHorizontally(
                animationSpec = tween(TRANSITION_DURATION),
                initialOffsetX = { fullWidth ->
                    if (movingRight) fullWidth else -fullWidth
                }
            )
        },
        predictivePopExitTransition = { _ ->
            val movingRight = destinationPosition(targetState.destination.route) >
                    destinationPosition(initialState.destination.route)
            slideOutHorizontally(
                animationSpec = tween(TRANSITION_DURATION),
                targetOffsetX = { fullWidth ->
                    if (movingRight) -fullWidth else fullWidth
                }
            )
        },
    ) {
        composable(AppDestinations.TERMINAL.name) {
            Terminal(terminalCommandChannel = appViewModel.terminalCommandChannel)
        }
        composable(AppDestinations.HISTORY.name) {
            History(onHistoryItemExecuteClick = { command ->
                appViewModel.onItemExecuteClicked(command)
                navController.navigate(AppDestinations.TERMINAL.name) {
                    popUpTo(AppDestinations.TERMINAL.name) { saveState = true }
                    launchSingleTop = true
                    restoreState = true
                }
            })
        }
        composable(AppDestinations.Scripts.name) {
            Script(onScriptItemExecuteClick = { command ->
                appViewModel.onItemExecuteClicked(command)
                navController.navigate(AppDestinations.TERMINAL.name) {
                    popUpTo(AppDestinations.TERMINAL.name) { saveState = true }
                    launchSingleTop = true
                    restoreState = true
                }
            })
        }
    }
}