"""
Runs the tokeo CLI: the app class ```Tokeo```, its test variant
```TokeoTest``` and the entry point ```main```.
"""

import os
import sys
import signal
import tokeo.core.utils.strict  # noqa: F401
from cement import App, TestApp
from cement.core.exc import CaughtSignal
from cement.utils import fs
from .core.exc import TokeoBaseException
from .controllers.base import BaseController


class Tokeo(App):
    """
    The Tokeo CLI application core class.

    Extends the Cement App class to provide a configurable and extensible
    CLI application framework. Tokeo applications use the Cement framework
    for command-line parsing, configuration management, logging, and more.

    ### Notes

    - The application includes several extensions by default:
        colorlog, generate, pdoc, appenv, print, jinja2, and yaml
    - The application's configuration is loaded from the YAML files of
        config/tokeo by appenv, for log, pdoc and generate
    - Signal handling (SIGINT, SIGTERM) is automatically managed

    """

    class Meta:
        # this app name
        label = 'tokeo'

        # this app main path
        main_dir = os.path.dirname(fs.abspath(__file__))

        # the defaults of the config section
        config_defaults = {
            'tokeo': dict(
                # run the app in debug mode
                debug=False,
                # absolute folder of the host config, null for none
                host_config_dir=None,
                # directory of the crash files of the services, null writes none
                crash_dir=None,
                # signal that dumps the stacks of all threads, null dumps none
                thread_dump_signal=None,
            ),
        }

        # call sys.exit() on close
        exit_on_close = True

        # enforce compatibility for cement v3.2+
        framework_logging = False

        # load additional framework extensions
        extensions = [
            'colorlog',
            'generate',
            'tokeo.ext.pdoc',
            'tokeo.ext.appenv',
            'tokeo.ext.print',
            'tokeo.ext.jinja2',
            'tokeo.ext.yaml',
        ]

        # register handlers
        handlers = [
            BaseController,
        ]

        # configuration file suffix
        config_file_suffix = '.yaml'

        # set the log handler
        log_handler = 'colorlog'


class TokeoTest(TestApp, Tokeo):
    """
    A specialized subclass of Tokeo designed for testing purposes.

    This class extends both TestApp from the Cement framework and the Tokeo
    application class to provide a testing environment for Tokeo applications.
    It sets its own Meta (label, extensions, log handler) to suit automated
    testing.

    ### Example

    ```python
    # Basic test setup
    from tokeo.main import TokeoTest

    with TokeoTest() as app:
        app.run()
        # Perform assertions on app state

    ```

    ### Notes

    - Uses standard logging instead of colorlog for cleaner test output
    - Includes a smaller set of extensions to reduce test complexity: appenv,
        print and yaml, a test app sets its own list for more
    - Appends '_test' to the app label; appenv strips it again and runs the
        app in the testing environment with the config of ```config/tokeo```

    """

    class Meta:
        # this app test name
        label = f'{Tokeo.Meta.label}_test'

        # load additional framework extensions
        extensions = [
            'tokeo.ext.appenv',
            'tokeo.ext.print',
            'tokeo.ext.yaml',
        ]

        # set the log handler
        log_handler = 'logging'


def main():
    """
    Main entry point for the Tokeo application.

    Creates a Tokeo application instance, runs it, and handles any exceptions
    that may occur during execution. This function serves as the primary entry
    point when running Tokeo as a command-line application.

    ### Notes

    : Returns nothing; the process exit code is set on ```app.exit_code``` and
        applied on close via the app's exit_on_close behavior

    : An AssertionError and a TokeoBaseException, when a tokeo specific error
        occurs and is not handled, are caught and reported with exit code 1;
        a CaughtSignal (SIGINT/SIGTERM) is caught and exits with code 0

    """
    app = None
    try:
        app = Tokeo()
        with app:
            # dynamic embed tokeo-ramani template package
            # if not installed only blueprints for `tokeo generate` are missing
            # the template package is not necessary to run apps with tokeo framework
            try:
                import tokeo.ramani  # noqa: F401

                app._meta.template_module = 'tokeo.ramani'
            except ImportError:
                pass

            app.run()

    except (TokeoBaseException, AssertionError) as e:
        # a clean message for any error from setup or run; app is already bound,
        # so the application logger is used when it is available
        if app and app.log:
            app.log.error(f'{type(e).__name__}:')
            app.log.error(e.args[0] if e.args else str(e))
        else:
            print(f'{type(e).__name__}:')
            print(e.args[0] if e.args else str(e))

        # an error may name its own exit code, e.g. 2 of the vault
        if app:
            app.exit_code = getattr(e, 'exit_code', 1)

        if app and app.debug is True:
            import traceback

            traceback.print_exc()

    except CaughtSignal as e:
        # Default Cement signals are SIGINT and SIGTERM, exit 0 (non-error)
        if e.signum == signal.SIGINT:
            print('\nstopped by Ctrl-C')
        elif e.signum == signal.SIGTERM:
            print('\nterminated by SIGTERM')
        else:
            print(f'\n{e}')

        if app:
            app.exit_code = 0

    # exit_on_close ends the process when the ```with``` exits normally; if setup
    # or run raised, the error was handled above and the code is applied here
    sys.exit(app.exit_code if app else 9)


if __name__ == '__main__':
    main()
