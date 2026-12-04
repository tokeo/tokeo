"""
Runs a web interface with NiceGUI in Tokeo applications. In compliance with
NiceGUI 3.x architecture, this module strictly manages server state,
configuration, and dynamic route orchestration without defining any global UI
elements.

The extension provides file monitoring capabilities for hot reloading during
development, with both watchdog-based monitoring (preferred) and a fallback
polling mechanism.

### Features

- Enforces multi-user safety by orchestrating routes programmatically
  (no global UI elements, per NiceGUI 3.x)
- Integrates FastAPI for headless REST endpoints and custom OpenAPI docs
- Hot-reloads during development via Watchdog file watching
- Exposes a helper for arbitrary HTML elements via ```app.nicegui.ux```
- Lets other extensions add their parts to ```app.nicegui``` by the hook
  ```tokeo_nicegui_extend```, e.g. the pocketbase extension its live data as
  ```app.nicegui.pb```
- Imports NiceGUI only on the first access to ```app.nicegui```, so a process
  that never touches it, e.g. a worker, does not carry NiceGUI
- Ships sensible configuration defaults for most use cases
- Manages the full server lifecycle through Tokeo application hooks

"""

import sys
from sys import argv, executable as sys_executable
from os import execv as os_execv
from os.path import basename, isdir, join
from time import monotonic
from asyncio import sleep as asyncio_sleep

from tokeo.ext.argparse import Controller
from tokeo.core.cement.service import start_service
from tokeo.core.exc import TokeoError
from tokeo.core.utils.modules import resolve_module, resolve_object
from cement.core.meta import MetaMixin
from cement import ex


class TokeoNiceguiError(TokeoError):
    """
    Tokeo NiceGUI extension specific errors.

    This exception class is raised when the NiceGUI extension encounters
    errors during setup, configuration, or operation.

    ### Notes

    - Used for NiceGUI-specific error conditions like configuration issues,
        file watching problems, or missing dependencies
    - Inherits from the base TokeoError class to maintain error handling
        consistency across the framework

    """

    pass


try:
    from watchdog.observers import Observer
    from watchdog.events import PatternMatchingEventHandler

    class TokeoNiceguiWatchdogEventHandler(PatternMatchingEventHandler):
        """
        Event handler for watchdog to monitor file changes.

        This class extends PatternMatchingEventHandler to handle file system
        events detected by watchdog. When file changes are detected that match
        the configured patterns, it triggers the reload callback.

        ### Args

        - **patterns** (list): List of file patterns to watch for changes
        - **ignore_patterns** (list): List of file patterns to ignore
        - **ignore_directories** (bool): Whether to ignore directory events
        - **case_sensitive** (bool): Whether patterns are case sensitive
        - **callback** (callable): Function to call when changes are detected

        ### Notes

        - Used for hot-reloading functionality during development
        - Monitors file changes based on configured patterns
        - Calls the provided callback function when changes are detected
        - Only available when the watchdog package is installed
        - The patterns use glob syntax and match the full path (e.g., **/*.py
            for all Python files at any depth)
        - The callback will be invoked without arguments whenever a matching
            file system event is detected

        """

        #: Event types that mean a file really changed
        WATCH_EVENTS = frozenset({'created', 'deleted', 'modified', 'moved'})

        def __init__(self, patterns=None, ignore_patterns=None, ignore_directories=False, case_sensitive=False, callback=None):
            super().__init__(
                patterns=patterns, ignore_patterns=ignore_patterns, ignore_directories=ignore_directories, case_sensitive=case_sensitive
            )
            self.callback = callback

        def on_any_event(self, event):
            """
            Handle any file system event by calling the callback.

            ### Args

            - **event** (FileSystemEvent): The file system event that was detected

            ### Notes

            : Called automatically by watchdog on a matching file system event

            : Only invokes the callback if one was provided during initialization

            """
            if self.callback and event.event_type in self.WATCH_EVENTS:
                self.callback()

except ImportError:

    class TokeoNiceguiWatchdogEventHandler:
        """
        Fallback event handler when watchdog is not available.

        This class provides a placeholder implementation that raises an error
        when instantiated, indicating that the watchdog library is missing.

        ### Args

        - **patterns** (list): List of file patterns to watch for changes
        - **ignore_patterns** (list): List of file patterns to ignore
        - **ignore_directories** (bool): Whether to ignore directory events
        - **case_sensitive** (bool): Whether patterns are case sensitive
        - **callback** (callable): Function to call when changes are detected

        ### Raises

        - **TokeoNiceguiError**: Always raised to indicate watchdog is missing

        ### Notes

        : Used when the watchdog package is not installed

        : Raises an error to indicate watchdog is required for file monitoring

        """

        def __init__(self, patterns=None, ignore_patterns=None, ignore_directories=True, case_sensitive=False, callback=None):
            raise TokeoNiceguiError('Watchdog library is missing to observe file changes')

        def on_any_event(self, event):
            """
            Placeholder method for handling file system events.

            ### Args

            - **event** (FileSystemEvent): The file system event that was detected

            ### Notes

            : This method is never called as initialization always raises an error

            """
            pass


def check_user_context():
    """
    Check that UI elements are only instantiated inside a user's active page route.
    Stores the validation flag directly on the NiceGUI client object to eliminate
    the need for external ContextVars.

    ### Raises

    - **TokeoNiceguiError**: If no page of a visitor is built, in the global
        scope or in a background task

    ### Notes

    : The slot stack of the asyncio task tells whether a page is built; it
        is read before ```context.client```, which makes a script client of
        nicegui in the global scope

    """
    # lazy: only a page that is built needs nicegui
    from nicegui import context, core as nicegui_core
    from nicegui.slot import Slot

    # no slot means no page runs; context.client would make a script client
    # of nicegui then, so it is not touched before
    if not Slot.get_stack():
        if nicegui_core.app.is_started:
            # fmt: off
            raise TokeoNiceguiError(
                'CRITICAL: No active NiceGUI client context found. '
                'Are you trying to instantiate a UI element outside of a route?'
            )
            # fmt: on
        # fmt: off
        raise TokeoNiceguiError(
            'CRITICAL: Attempted to create an UI element in the global scope! '
            'UI elements must only be created inside an active page route function.'
        )
        # fmt: on

    client = context.client

    # the client passed the check before
    if getattr(client, '_tokeo_user_context_checked', False):
        return

    # the script client of nicegui is the global scope as well
    if client is nicegui_core.script_client:
        # fmt: off
        raise TokeoNiceguiError(
            'CRITICAL: Attempted to create an UI element in the global scope! '
            'UI elements must only be created inside an active page route function.'
        )
        # fmt: on

    # mark the client as checked
    client._tokeo_user_context_checked = True


class NiceguiElementHelper:
    """
    Helper class to facilitate creation of NiceGUI elements.

    This class provides a simple way to dynamically create NiceGUI elements
    using attribute access, supporting both standard elements and text elements.
    It expands NiceGUI's capabilities by allowing access to HTML elements that
    aren't directly exposed by the NiceGUI API.

    ### Notes

    - Accessible via app.nicegui.ux in Tokeo applications
    - Creates HTML elements dynamically based on attribute access
    - Handles both empty elements and text-containing elements
    - Allows creating any HTML element even if not directly supported by NiceGUI

    """

    def __getattr__(self, tag):
        """
        Dynamically create element factory functions for NiceGUI.

        This method is called when an attribute is accessed that doesn't exist,
        and returns a function that creates NiceGUI elements with the given tag.

        ### Args

        - **tag** (str): The HTML tag name for the element

        ### Returns

        - **callable**: A function that creates NiceGUI elements

        ### Notes

        - The returned function creates either an Element or a TextElement
            depending on whether text content is provided
        - Usage example: app.nicegui.ux.article("My content") creates
            a <article> element

        """

        def wrapper(text=None, *args, **kwargs):
            from nicegui.element import Element
            from nicegui.elements.mixins.text_element import TextElement

            # check multi-user safety BEFORE creating the new element
            check_user_context()

            if text is None:
                return Element(tag=tag)
            else:
                return TextElement(tag=tag, text=text)

        return wrapper


class TokeoNicegui(MetaMixin):
    """
    Main controller for the NiceGUI web server environment.

    Orchestrates the FastAPI backend, configures the server, and starts the
    NiceGUI engine. It serves as the primary interface between the Tokeo
    application and the NiceGUI library, ensuring that dynamic routes and
    APIs are mapped before the server binds to the port.

    ### Notes

    - Provides direct access to NiceGUI components via ```ui``` and
        ```fastapi_app``` attributes
    - Manages file monitoring for hot-reloading during development
    - Handles application configuration and startup/shutdown lifecycle
    - Exposes a custom element helper ```ux``` for creating arbitrary HTML elements

    ### Reminders

    .. warning::

        Set a non-empty ```storage_secret``` in production. Without it the
        signed session and per-user storage is not protected and tampering
        becomes possible. Leave it unset only for local development.

    """

    class Meta:
        """Extension meta-data."""

        # Label of this extension
        label = 'tokeo.nicegui'

        # Name of the config section
        config_section = 'nicegui'

        # Defaults of the config section
        config_defaults = dict(
            # host the web server listens on
            host='127.0.0.1',
            # port the web server listens on
            port='4123',
            # module:function that maps the pages and apis at startup
            routes=None,
            # title of the pages, also the start of the welcome message
            title='Tokeo NiceGUI',
            # favicon of the pages, path, url or emoji
            favicon=None,
            # content of the viewport meta tag
            viewport='width=device-width, initial-scale=1',
            # dark mode: True, False or None to follow the browser
            dark=None,
            # load tailwind css
            tailwind=True,
            # unocss preset to load, None loads no unocss
            unocss=None,
            # use the production builds of vue and quasar
            prod_js=True,
            # message logged when nicegui runs, None builds it from title
            welcome_message=None,
            # module that serves the openapi schema and its docs pages
            openapi_custom_module=None,
            # endpoints in the openapi: none, internal, page or all
            openapi_documentation=None,
            # url of the openapi schema, None serves no openapi
            openapi_url=None,
            # url of the swagger page, None serves none
            openapi_swagger_url=None,
            # url of the redoc page, None serves none
            openapi_redoc_url=None,
            # secret that signs the session and the per-user storage
            storage_secret=None,
            # extra arguments of the session middleware
            session_middleware_kwargs=None,
            # seconds between two refreshes of active bindings
            binding_refresh_interval=0.5,
            # seconds a client may take to reconnect
            reconnect_timeout=5.0,
            # messages kept to resend after a reconnect
            message_history_length=1000,
            # cache-control header of the static files
            cache_control_directives='public, max-age=31536000, immutable, stale-while-revalidate=31536000',
            # directory watched by --hotload, None watches site of main_dir
            hotload_dir=None,
            # glob patterns of the files that trigger a hotload, matched against
            # the full path, **/ for any depth
            hotload_includes='**/*.py',
            # glob patterns of the files ignored by the hotload, matched alike
            hotload_excludes='**/.*, **/*.py[cod], **/.sw.*, **/~*',
            # seconds between two checks for changes
            hotload_interval_seconds=2.0,
            # seconds without a change before the hotload restarts
            hotload_settle_seconds=1.5,
            # log level of uvicorn
            logging_level='warning',
            # dict of arguments of ui.run that replace the ones above
            run_kwargs=None,
        )

    #: (Application) The Cement application instance, set on setup
    app = None

    # whether NiceGUI is imported and the other extensions added their parts
    _loaded = False

    @property
    def ui(self):
        """(module) The ```ui``` module of NiceGUI for the elements of a page."""
        if not self._loaded:
            self._load()
        return self._ui

    @property
    def fastapi_app(self):
        """(App) The FastAPI app of NiceGUI for routes and apis."""
        if not self._loaded:
            self._load()
        return self._fastapi_app

    @property
    def ux(self):
        """(NiceguiElementHelper) Helper that creates any HTML element."""
        if not self._loaded:
            self._load()
        return self._ux

    def __getattr__(self, name):
        # a part of another extension, e.g. pb, appears with the first access
        if name.startswith('_') or self._loaded:
            raise AttributeError(name)
        self._load()
        return getattr(self, name)

    def _load(self):
        """
        Import NiceGUI and let the other extensions add their parts, once.

        Runs on the first access to ```ui```, ```fastapi_app```, ```ux``` or a
        part of another extension, so a process that never touches
        ```app.nicegui``` does not import NiceGUI. The hook
        ```tokeo_nicegui_extend``` runs here; a function of the hook adds its
        part by ```app.nicegui.extend(name, obj)```.

        ### Example

        ```python
        def myext_extend_nicegui(app):
            app.nicegui.extend('my', MyNiceguiPart(app))

        def load(app):
            # without the nicegui extension the hook is not defined, Cement
            # ignores a function hooked to it
            app.hook.register('tokeo_nicegui_extend', myext_extend_nicegui)
        ```

        """
        self._loaded = True
        # lazy: importing NiceGUI costs about 49 MB per process
        from nicegui import ui, app as fastapi_app

        self._ui = ui
        self._fastapi_app = fastapi_app
        self._ux = NiceguiElementHelper()
        for res in self.app.hook.run('tokeo_nicegui_extend', self.app):
            pass

    def extend(self, name, obj):
        """
        Add a part of another extension to ```app.nicegui```.

        ### Args

        - **name** (str): The name of the part, e.g. ```pb``` for
            ```app.nicegui.pb```
        - **obj** (Any): The part

        ### Raises

        - **TokeoNiceguiError**: If the name is taken already

        ### Notes

        : Called by a function of the hook ```tokeo_nicegui_extend```, which
            runs on the first access to ```app.nicegui```

        """
        if hasattr(self, name):
            raise TokeoNiceguiError(f'app.nicegui.{name} exists already, another extension took the name')
        setattr(self, name, obj)

    def _setup(self, app):
        """
        Set up the NiceGUI extension.

        Initializes configuration, UI access, and file monitoring components.
        This method is called during application startup to prepare the NiceGUI
        extension for use.

        ### Args

        - **app** (Application): The Cement application instance

        """
        # save pointer to app
        self.app = app
        # prepare the config
        self.app.config.merge({self._meta.config_section: self._meta.config_defaults}, override=False)
        # the routes function as module:function, resolved at startup
        self._routes = self._config('routes')
        self._openapi_custom_module = self._config('openapi_custom_module')
        self._openapi_url = self._config('openapi_url')
        self._openapi_swagger_url = self._config('openapi_swagger_url')
        self._openapi_redoc_url = self._config('openapi_redoc_url')
        # test welcome message
        self._welcome_message = self._config('welcome_message')
        if self._welcome_message is None:
            self._welcome_message = f'{self._config("title")} ready to go on'
        # watchdog files components
        self._hotload_dir = None
        self._watchdog_hotload_requested = False
        self._watchdog_last_event_time = 0.0
        self._watchdog_observer = None
        self._watchdog_handler = None

    def _config(self, key, **kwargs):
        """
        Get configuration value from the extension's config section.

        This is a convenient wrapper around the application's config.get method,
        accessing values from the extension's config section.

        ### Args

        - **key** (str): Configuration key to retrieve

        ### Keyword Args

        - **kwargs**: Additional arguments passed to config.get()

        ### Returns

        - **Any**: The configuration value for the specified key

        ### Notes

        : Uses the extension's config_section as defined in Meta

        : Passes through any additional arguments to config.get()

        """
        return self.app.config.get(self._meta.config_section, key, **kwargs)

    def _setup_watchdog(self):
        """
        Set up watchdog observer to watch for file changes.

        Configures and starts the watchdog observer to monitor specified
        directories for file changes that should trigger a hot reload.

        ### Notes

        - Uses the config to determine which files to watch
        - Sets up a callback that will trigger a hotload when changes are detected
        - Starts the observer in a separate thread to monitor for changes

        """
        # Use configuration
        hotload_dir = self._hotload_dir
        includes = self._config('hotload_includes', fallback='**/*.py')
        excludes = self._config('hotload_excludes', fallback='')
        # Convert string patterns to lists
        include_patterns = [p.strip() for p in includes.split(',') if p.strip()]
        exclude_patterns = [p.strip() for p in excludes.split(',') if p.strip()]
        # Create event handler that will trigger hotload on file changes
        self._watchdog_handler = TokeoNiceguiWatchdogEventHandler(
            patterns=include_patterns,
            ignore_patterns=exclude_patterns,
            ignore_directories=False,
            case_sensitive=False,
            callback=self._watchdog_on_event,
        )
        # Create observer
        self._watchdog_observer = Observer()
        # Create scheduler
        self._watchdog_observer.schedule(self._watchdog_handler, hotload_dir, recursive=True)
        # Start the observer
        self._watchdog_observer.start()

    def _watchdog_on_event(self):
        """
        Record a detected file change for the hotload loop.

        ### Notes

        - Runs on the watchdog observer thread
        - Stores the time of the change so ```_watch_file_changes``` can wait
            for the burst to finish before restarting

        """
        self._watchdog_hotload_requested = True
        self._watchdog_last_event_time = monotonic()

    async def _watch_file_changes(self):
        """
        Asynchronously monitor for file changes and handle app hot reload.

        ### Notes

        - Runs as an asynchronous task in the FastAPI event loop
        - Checks the flag every ```hotload_interval_seconds```
        - Waits for ```hotload_settle_seconds``` of quiet, so a burst of writes
            collapses into a single restart
        - Triggers FastAPI shutdown, which restarts the app through the hooks

        """
        interval = float(self._config('hotload_interval_seconds'))
        settle = float(self._config('hotload_settle_seconds'))
        while True:
            if self._watchdog_hotload_requested and monotonic() - self._watchdog_last_event_time >= settle:
                self.fastapi_app.shutdown()
                break
            await asyncio_sleep(interval)

    def startup(self, hotload_dir=None, hotload=False):
        """
        Start the NiceGUI web server with Tokeo integration.

        Maps the routes by the configured function, sets up file monitoring if
        requested, and starts the NiceGUI server. This is the main entry point
        for running the NiceGUI web application.

        ### Args

        - **hotload_dir** (str, optional): Directory to monitor for file changes
        - **hotload** (bool): Whether to enable hot reloading functionality

        ### Raises

        - **TokeoNiceguiError**: If routes is set but no string, or the
            openapi is on without an openapi_custom_module that loads and
            has the functions for it
        - **TokeoModulesLoadError**: If the routes function cannot be loaded

        ### Notes

        - Calls the routes function, given as module:function, which maps
            the pages and apis
        - Watches for hotload the given dir, else the hotload_dir of the
            config, else the site dir of the app package, always recursive;
            without that dir it warns and runs without hotload
        - Loads and configure OpenAPI endpoint and custom swagger and redoc ui
            from the openapi_custom_module, without it the openapi cannot
            be switched on
        - Starts the NiceGUI server with configuration from the application

        """
        # a misconfigured routes option cannot be fixed
        # validate before start and always raise
        if self._routes is not None and not isinstance(self._routes, str):
            raise TokeoNiceguiError(
                f'Misconfiguration for route handler. Must be null or module:function, but is: [{str(type(self._routes))}]'
            )

        try:
            # map the pages and apis by the routes function
            if self._routes:
                resolve_object(self._routes)()

        except Exception as err:
            # when hotload a failed start stays running, so the next save
            # can fix the error. _setup_watchdog() runs further down and
            # is reached either way.
            if hotload:
                self.app.log.error(f'Loading routes failed: {err}', exc_info=True)
            else:
                # otherwise a failed start is a fail start and stops
                raise

        # check config for watchdog
        if hotload:
            # the given dir, else the config, else the site dir of the app
            self._hotload_dir = hotload_dir or self._config('hotload_dir', fallback=None) or join(self.app._meta.main_dir, 'site')
            if isdir(self._hotload_dir):
                # activate watchdog
                self._setup_watchdog()
                # Create the file monitor task to run in the FastAPI's event loop
                self.fastapi_app.on_startup(self._watch_file_changes)
            else:
                self.app.log.warning(f'Hotload is off, the dir to watch does not exist: {self._hotload_dir}')

        # use custom welcome message
        self.fastapi_app.on_startup(
            # fmt: off
            lambda: self.app.log.info(
                f'{self._welcome_message} {", ".join([x for x in self.fastapi_app.urls])}'
            )
            # fmt: on
        )

        # config the openapi service and customizing
        if self._config('openapi_documentation') and self._openapi_url:
            # the openapi of the app comes from its own module only, checked
            # before anything is set up
            if not self._openapi_custom_module:
                raise TokeoNiceguiError('openapi_documentation and openapi_url need an openapi_custom_module')
            try:
                openapi_custom_module = resolve_module(self._openapi_custom_module)
                get_openapi_custom = openapi_custom_module.get_openapi_custom
                swagger_ui_html = openapi_custom_module.custom_swagger_ui_html if self._openapi_swagger_url else None
                redoc_html = openapi_custom_module.custom_redoc_html if self._openapi_redoc_url else None
            except (TokeoError, AttributeError) as err:
                raise TokeoNiceguiError(f'openapi_custom_module {self._openapi_custom_module!r} cannot serve the openapi: {err}') from err
            # define general openapi.json url
            self.fastapi_app.openapi_url = self._openapi_url
            # setup openapi
            self.fastapi_app.setup()
            # customize get_openapi options
            self.fastapi_app.openapi = get_openapi_custom
            # launch swagger doc
            if swagger_ui_html:
                self.fastapi_app.get(self._openapi_swagger_url, include_in_schema=False)(swagger_ui_html)
            # launch redoc doc
            if redoc_html:
                self.fastapi_app.get(self._openapi_redoc_url, include_in_schema=False)(redoc_html)

        # config
        nicegui_run_config = dict(
            host=self._config('host'),
            port=int(self._config('port')),
            title=self._config('title'),
            favicon=self._config('favicon'),
            viewport=self._config('viewport'),
            dark=self._config('dark'),
            tailwind=self._config('tailwind'),
            prod_js=self._config('prod_js'),
            unocss=self._config('unocss'),
            storage_secret=self._config('storage_secret'),
            session_middleware_kwargs=self._config('session_middleware_kwargs'),
            binding_refresh_interval=float(self._config('binding_refresh_interval')),
            reconnect_timeout=float(self._config('reconnect_timeout')),
            message_history_length=int(self._config('message_history_length')),
            cache_control_directives=self._config('cache_control_directives'),
            uvicorn_logging_level=self._config('logging_level'),
            endpoint_documentation=self._config('openapi_documentation'),
            # config fixed
            show_welcome_message=False,
            show=False,
            native=False,
            reload=False,
            fastapi_docs=False,
            uvicorn_reload_dirs=None,
            uvicorn_reload_includes=None,
            uvicorn_reload_excludes=None,
            on_air=None,
        )
        # overwrite by any custom nicegui run kwargs
        overwrite_with_run_kwargs = self._config('run_kwargs')
        if overwrite_with_run_kwargs and isinstance(overwrite_with_run_kwargs, dict):
            for k, v in overwrite_with_run_kwargs.items():
                nicegui_run_config[k] = v
        # spin up the service
        self.ui.run(**nicegui_run_config)

    def shutdown(self):
        """
        Clean up resources when application shuts down.

        Stops the watchdog observer if it's running to prevent resource leaks.
        This method is called during application shutdown to ensure proper
        cleanup of NiceGUI resources.

        ### Notes

        - Only stops the watchdog observer if it's running
        - Uses a timeout to prevent hanging during shutdown
        - Called automatically by the pre_close application hook

        """
        # Stop watchdog observer if running
        if self._watchdog_observer and self._watchdog_observer.is_alive():
            self._watchdog_observer.stop()
            self._watchdog_observer.join(timeout=1)

    def hotload(self):
        """
        Restart the application when file changes are detected.

        If watchdog has detected file changes, this method will restart the
        application process to apply the changes. This enables the hot-reloading
        functionality during development.

        ### Notes

        - Only restarts if the _watchdog_hotload_requested flag is set
        - Performs a full process restart to ensure clean reloading
        - Called automatically by the post_close application hook
        - Logs a message indicating that hotload is in progress
        - Restarts the command line as given, e.g. ```python -m app.main```
            stays a module and is not started as a script

        """

        # only needed for the replacement itself
        from multiprocessing.util import _exit_function as mp_exit_function

        if self._watchdog_hotload_requested:
            self.app.log.info('Hotload webservice ...')
            mp_exit_function()
            # the command line as given, with -m or options of the interpreter
            os_execv(sys_executable, [sys_executable] + sys.orig_argv[1:])


class TokeoNiceguiController(Controller):
    """
    Command-line controller for NiceGUI functionality.

    This controller provides CLI commands for starting and managing the NiceGUI
    web server. It integrates with the Tokeo command-line interface to allow
    users to start and manage the web application from the command line.

    """

    class Meta:
        """Controller meta-data."""

        label = 'nicegui'
        stacked_type = 'nested'
        stacked_on = 'base'
        subparser_options = dict(metavar='')
        help = 'start web frontend server'
        description = 'Start the tokeo nicegui webservice.'
        epilog = f'Example: {basename(argv[0])} nicegui serve'

    def _setup(self, app):
        """
        Set up the controller with the application.

        ### Args

        - **app** (Application): The Cement application instance

        """
        super()._setup(app)

    @ex(
        help='serve the webserver service',
        description='Spin up the webserver.',
        arguments=[
            (
                ['--hotload'],
                dict(
                    action='store_true',
                    help='on file change hotload the service',
                ),
            ),
            (
                ['--hotload-dir'],
                dict(
                    type=str,
                    default=None,
                    help='root dir to check for filechanges for hotload',
                ),
            ),
        ],
    )
    def serve(self):
        """
        Start the NiceGUI web server.

        This command initializes and starts the NiceGUI web server with
        the configured options, including optional hot reloading.

        ### Args

        - **--hotload** (flag): Enable hot-reloading for development
        - **--hotload-dir** (str): Directory to monitor for file changes

        ### Notes

        - Delegates to the app.nicegui.startup() method
        - Passes command-line arguments to control hot-reloading behavior
        - The server runs until interrupted (Ctrl+C) or a file change
            triggers restart

        """
        start_service(self.app, 'nicegui', 'niceg')
        self.app.nicegui.startup(
            hotload_dir=self.app.pargs.hotload_dir,
            hotload=self.app.pargs.hotload,
        )


def _get_decorator_path_param(args):
    """
    Read the first positional decorator argument as a display string.

    ### Args

    - **args** (list|None): AST argument nodes of the decorator call

    ### Returns

    - **str|None**: The first argument as a quoted or plain value,
        '...path...' when it cannot be read, or None when args is None

    """
    if args is None:
        return None
    try:
        value = args[0].value
        return f'"{value}"' if isinstance(value, str) else f'{value}'
    except Exception:
        return '...path...'


def tokeo_nicegui_pdoc_render_decorator(app, func, decorator, args, kwargs):
    """
    Handle docstrings for nicegui decorators in pdoc.

    This function provides custom handling for NiceGUI decorators during
    documentation generation with pdoc. It extracts path parameters from
    decorators and loads appropriate docstrings.

    ### Args

    - **app** (Application): The Cement application instance
    - **func** (function): The function being decorated
    - **decorator** (str): The decorator string
    - **args** (list): Positional arguments to the decorator

    ### Keyword Args

    - **kwargs** (dict): Keyword arguments to the decorator

    ### Returns

    - **dict|None**: Dictionary with decorator information or None if not handled

    ### Notes

    - Handles FastAPI route decorators (@app.nicegui.fastapi_app.get,
        @app.nicegui.fastapi_app.post)
    - Handles NiceGUI page decorators (@app.nicegui.ui.page, @ui.page)
    - Extracts parameters values for better documentation

    """
    # map every accepted decorator alias to its docstring key; all share the
    # same path-param extraction, so only the docstring key differs
    docstring_keys = {
        '@app.nicegui.fastapi_app.get': 'fastapi.get',
        '@fastapi_app.get': 'fastapi.get',
        '@fa.get': 'fastapi.get',
        '@app.nicegui.fastapi_app.post': 'fastapi.post',
        '@fastapi_app.post': 'fastapi.post',
        '@fa.post': 'fastapi.post',
        '@app.nicegui.ui.page': 'nicegui.page',
        '@nicegui.ui.page': 'nicegui.page',
        '@ui.page': 'nicegui.page',
    }
    key = docstring_keys.get(decorator)
    if key is None:
        return None
    return dict(
        decorator=decorator,
        params=_get_decorator_path_param(args),
        docstring=app.pdoc.find_docstring('decorator', key),
    )


def tokeo_nicegui_extend_app(app):
    """
    Extend the application with NiceGUI functionality.

    This function adds the NiceGUI extension to the application and
    initializes it, making it available as app.nicegui.

    ### Args

    - **app** (Application): The Cement application instance

    ### Notes

    : This function is called during application setup

    : It creates the TokeoNicegui instance and attaches it to the app
        as app.nicegui

    """
    app.extend('nicegui', TokeoNicegui(app))
    app.nicegui._setup(app)


def tokeo_nicegui_shutdown(app):
    """
    Handle application shutdown for NiceGUI.

    Properly cleans up NiceGUI resources when the application is shutting down.

    ### Args

    - **app** (Application): The Cement application instance

    ### Notes

    : Called during application shutdown to properly close connections

    : Important for clean application termination without resource leaks

    """
    app.nicegui.shutdown()


def tokeo_nicegui_hotload(app):
    """
    Handle hot reloading for NiceGUI.

    Triggers application restart if file changes have been detected.
    This function is called after the application has closed to implement
    the hot-reload functionality.

    ### Args

    - **app** (Application): The Cement application instance

    ### Notes

    - Called after application shutdown to check if a restart is needed
    - Only triggers a restart if file changes were detected
    - Uses Python's execv to replace the current process with a new one

    """
    app.nicegui.hotload()


def load(app):
    """
    Load the NiceGUI extension into a Tokeo application.

    Registers the controller and hooks needed for NiceGUI integration.
    This function is the main entry point for the extension, called by Cement
    during the application initialization process.

    ### Args

    - **app** (Application): The Cement application instance

    ### Notes

    - Registers the TokeoNiceguiController for CLI commands
    - Sets up hooks for application lifecycle integration
    - Integrates with pdoc for documentation generation
    - Defines the hook ```tokeo_nicegui_extend```, run on the first access
        to ```app.nicegui```, so other extensions add their parts whatever
        their order of loading

    """
    app.handler.register(TokeoNiceguiController)
    app.hook.define('tokeo_nicegui_extend')
    app.hook.register('post_setup', tokeo_nicegui_extend_app)
    app.hook.register('pre_close', tokeo_nicegui_shutdown)
    app.hook.register('post_close', tokeo_nicegui_hotload)
    app.hook.register('tokeo_pdoc_render_decorator', tokeo_nicegui_pdoc_render_decorator)
