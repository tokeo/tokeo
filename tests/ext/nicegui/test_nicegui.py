"""
Tests for tokeo.ext.nicegui without a running web server: the config and its
checks, the routes, apis and openapi docs set up by startup, the options
handed to ```ui.run```, the hotload by watchdog, the serve command, the ux
helper and the pdoc hook.

```ui.run``` is recorded instead of run, except for the page tests: they
run the app by ```NiceguiSimulation``` of ```tests.utils.nicegui```, in the
user simulation of nicegui without a browser. Every test starts and ends
with the global state of nicegui reset.
"""

import ast
import sys
import subprocess
import time
import types
import asyncio

import pytest
from cement.utils.misc import init_defaults
from fastapi import FastAPI
from nicegui import ui, app as nicegui_app
from nicegui.client import Client
from nicegui.testing.general import nicegui_reset_globals
from watchdog.events import FileCreatedEvent, FileModifiedEvent, FileMovedEvent, FileOpenedEvent, FileClosedNoWriteEvent
from tokeo.main import TokeoTest
from tokeo.core.utils.modules import TokeoModulesLoadError
from tokeo.ext.nicegui import (
    NiceguiElementHelper,
    TokeoNiceguiError,
    TokeoNiceguiWatchdogEventHandler,
    tokeo_nicegui_pdoc_render_decorator,
)
from tests.utils import ROOT_DIR, wait_until
from tests.utils.nicegui import NiceguiSimulation

#: The routes of the tests, _map_pages of this module
ROUTES = dict(routes=f'{__name__}:_map_pages')


class NiceguiTest(TokeoTest):
    """A test app with the nicegui extension and the given nicegui config."""

    class Meta:
        extensions = ['tokeo.ext.print', 'tokeo.ext.nicegui']

    def __init__(self, argv=None, **nicegui):
        config = init_defaults('nicegui')
        config['nicegui'].update(nicegui)
        super().__init__(argv=argv or [], config_defaults=config)


class NiceguiPdocTest(NiceguiTest):
    """A test app with the nicegui and the pdoc extension."""

    class Meta:
        extensions = ['tokeo.ext.print', 'tokeo.ext.pdoc', 'tokeo.ext.nicegui']


def _map_pages():
    # the route handler of the tests: a page with the ux helper and an api
    @ui.page('/')
    def index():
        ui.label('Hello tokeo')
        NiceguiElementHelper().article('An article by ux')

    @nicegui_app.get('/api/ping')
    def ping():
        return dict(pong=True)


def _make_module(monkeypatch, name, **attributes):
    # a module the config can name, importable during the test only
    module = types.ModuleType(name)
    vars(module).update(attributes)
    monkeypatch.setitem(sys.modules, name, module)
    return name


def _get_paths():
    # the paths the fastapi app of nicegui serves
    return {getattr(route, 'path', None) for route in nicegui_app.routes}


@pytest.fixture(autouse=True)
def nicegui_globals():
    """The global state of nicegui, reset before and after the test."""
    with nicegui_reset_globals():
        yield
    # routes, handlers and clients of this test do not reach the next one
    with nicegui_reset_globals():
        pass


@pytest.fixture(autouse=True)
def no_process_replacement(monkeypatch):
    """The calls of os.execv by hotload, recorded instead of replacing pytest."""
    replaced_calls = []
    monkeypatch.setattr('tokeo.ext.nicegui.os_execv', lambda path, argv: replaced_calls.append((path, argv)))
    monkeypatch.setattr('multiprocessing.util._exit_function', lambda: replaced_calls.append('exit_function'))
    return replaced_calls


@pytest.fixture
def runs(monkeypatch):
    """The options of each call of ui.run, recorded instead of serving."""
    calls = []
    monkeypatch.setattr(ui, 'run', lambda **options: calls.append(options))
    return calls


# setup


def test_nicegui_is_imported_only_on_the_first_access():
    """An app with the nicegui extension imports NiceGUI only when it uses it."""
    code = '\n'.join(
        [
            'import sys',
            'from tokeo.main import TokeoTest',
            'class AppTest(TokeoTest):',
            '    class Meta:',
            "        extensions = ['tokeo.ext.print', 'tokeo.ext.nicegui']",
            'with AppTest() as app:',
            "    print('nicegui' in sys.modules)",
            '    app.nicegui.ui',
            "    print('nicegui' in sys.modules)",
        ]
    )
    done_process = subprocess.run([sys.executable, '-c', code], cwd=ROOT_DIR, capture_output=True, text=True, timeout=60)
    assert done_process.stdout.splitlines() == ['False', 'True'], done_process.stderr


def test_setup_gives_ui_fastapi_app_and_ux():
    """app.nicegui gives the ui of nicegui, its fastapi app and the ux helper."""
    with NiceguiTest() as app:
        assert app.nicegui.ui is ui and app.nicegui.fastapi_app is nicegui_app
        assert isinstance(app.nicegui.ux, NiceguiElementHelper)


def test_setup_fills_the_defaults_and_keeps_given_config():
    """A given port stays, the other options get their defaults."""
    with NiceguiTest(port='8080') as app:
        nicegui_config = app.config.get_section_dict('nicegui')
    assert (nicegui_config['port'], nicegui_config['host'], nicegui_config['title']) == ('8080', '127.0.0.1', 'Tokeo NiceGUI')
    assert (nicegui_config['hotload_includes'], nicegui_config['routes'], nicegui_config['storage_secret']) == ('**/*.py', None, None)


@pytest.mark.parametrize(
    'nicegui_config, message',
    [
        ({}, 'Tokeo NiceGUI ready to go on'),
        (dict(title='Shop'), 'Shop ready to go on'),
        (dict(title='Shop', welcome_message='Up and running'), 'Up and running'),
    ],
    ids=['default', 'title', 'own'],
)
def test_setup_welcome_message(nicegui_config, message):
    """Without welcome_message the title makes the message."""
    with NiceguiTest(**nicegui_config) as app:
        assert app.nicegui._welcome_message == message


# startup


@pytest.mark.parametrize('hotload', [False, True])
@pytest.mark.parametrize('routes', [5, ['index'], dict(path='/')], ids=['int', 'list', 'dict'])
def test_startup_refuses_routes_other_than_a_string(runs, routes, hotload):
    """routes other than null or a string raises, also with hotload."""
    with NiceguiTest(routes=routes) as app:
        with pytest.raises(TokeoNiceguiError, match='Misconfiguration for route handler. Must be null or module:function'):
            app.nicegui.startup(hotload=hotload)
        assert app.nicegui._watchdog_observer is None
    assert runs == []


@pytest.mark.parametrize(
    'routes, reason',
    [(f'{__name__}:_no_pages', 'could not be found'), ('no.such.module:routes', "does not import: No module named 'no'")],
    ids=['function', 'module'],
)
def test_startup_routes_that_do_not_resolve(runs, routes, reason):
    """A missing routes function or module raises and serves nothing."""
    with NiceguiTest(routes=routes) as app:
        with pytest.raises(TokeoModulesLoadError, match=reason):
            app.nicegui.startup()
    assert runs == []


def test_startup_with_hotload_survives_a_failed_load(runs, tmp_path, monkeypatch):
    """With hotload a missing routes function is logged, watched and served."""
    with NiceguiTest(routes=f'{__name__}:_no_pages') as app:
        errors = []
        monkeypatch.setattr(app.log, 'error', lambda msg, **kw: errors.append(msg))
        app.nicegui.startup(hotload=True, hotload_dir=str(tmp_path))
        observer = app.nicegui._watchdog_observer
        assert observer.is_alive() and len(runs) == 1
    assert len(errors) == 1 and errors[0].startswith(f"Loading routes failed: '{__name__}:_no_pages' could not be found")
    # the close of the app stops the watchdog
    assert not observer.is_alive()


def test_startup_registers_the_pages_and_apis_of_the_route_handler(runs):
    """The route handler adds the page / and the api /api/ping before ui.run."""
    with NiceguiTest(**ROUTES) as app:
        app.nicegui.startup()
    assert '/' in Client.page_routes.values() and '/api/ping' in _get_paths()
    assert len(runs) == 1


def test_startup_runs_nicegui_with_the_config(runs):
    """ui.run gets the config as numbers where needed, never shows or reloads."""
    nicegui_config = dict(
        host='0.0.0.0', port='5000', binding_refresh_interval='0.2', message_history_length='10', storage_secret='s3cret'
    )
    with NiceguiTest(**nicegui_config) as app:
        app.nicegui.startup()
    (run,) = runs
    assert (run['host'], run['port'], run['binding_refresh_interval'], run['message_history_length']) == ('0.0.0.0', 5000, 0.2, 10)
    assert (run['title'], run['storage_secret'], run['reconnect_timeout'], run['uvicorn_logging_level']) == (
        'Tokeo NiceGUI',
        's3cret',
        5.0,
        'warning',
    )
    # what tokeo fixes, the auto reload of uvicorn included
    fixed_keys = ('show', 'native', 'reload', 'fastapi_docs', 'show_welcome_message')
    assert [run[key] for key in fixed_keys] == [False] * 5 and run['uvicorn_reload_dirs'] is None


@pytest.mark.parametrize(
    'run_kwargs, port', [(dict(port=9000, ssl_keyfile='key.pem'), 9000), ('port=9000', 4123)], ids=['dict', 'not_a_dict']
)
def test_startup_run_kwargs_win_over_the_config(runs, run_kwargs, port):
    """run_kwargs as dict replace and add options of ui.run, else not."""
    with NiceguiTest(run_kwargs=run_kwargs) as app:
        app.nicegui.startup()
    (run,) = runs
    assert run['port'] == port and ('ssl_keyfile' in run) is isinstance(run_kwargs, dict)


def test_startup_welcome_message_logged_when_nicegui_starts(monkeypatch):
    """The welcome message is logged once nicegui has started."""
    with NiceguiTest(welcome_message='Shop is up at') as app:
        infos = []
        monkeypatch.setattr(app.log, 'info', lambda msg, **kw: infos.append(msg))

        async def visit(simulation):
            assert any(info.startswith('Shop is up at') for info in infos)

        NiceguiSimulation(app).run(visit)


# openapi


@pytest.fixture
def openapi(monkeypatch):
    """The openapi options of the fastapi app of nicegui, startup sets them."""
    monkeypatch.setattr(nicegui_app, 'openapi_url', nicegui_app.openapi_url)
    monkeypatch.setattr(nicegui_app, 'openapi', nicegui_app.openapi)
    return dict(openapi_documentation='page', openapi_url='/openapi.json', openapi_swagger_url='/docs', openapi_redoc_url='/redoc')


def test_startup_openapi_with_custom_module(runs, openapi, monkeypatch):
    """A custom module gives the openapi schema and the swagger and redoc pages."""
    module = _make_module(
        monkeypatch,
        'tokeo_tests_openapi',
        get_openapi_custom=lambda: dict(openapi='3.1.0', info=dict(title='Shop', version='1')),
        custom_swagger_ui_html=lambda: 'swagger',
        custom_redoc_html=lambda: 'redoc',
    )
    with NiceguiTest(openapi_custom_module=module, **openapi) as app:
        app.nicegui.startup()
    assert nicegui_app.openapi() == dict(openapi='3.1.0', info=dict(title='Shop', version='1'))
    assert {'/openapi.json', '/docs', '/redoc'} <= _get_paths()
    assert runs[0]['endpoint_documentation'] == 'page'


def test_startup_openapi_without_custom_module_raises(runs, openapi):
    """Without a custom module the openapi does not start, nothing is set up."""
    with NiceguiTest(**openapi) as app:
        with pytest.raises(TokeoNiceguiError, match='openapi_documentation and openapi_url need an openapi_custom_module'):
            app.nicegui.startup()
    assert nicegui_app.openapi.__func__ is FastAPI.openapi and nicegui_app.openapi_url is None
    assert not runs


@pytest.mark.parametrize(
    'attributes, expected_missing',
    [
        (None, 'does not import'),
        (dict(custom_swagger_ui_html=str, custom_redoc_html=str), 'get_openapi_custom'),
        (dict(get_openapi_custom=dict, custom_redoc_html=str), 'custom_swagger_ui_html'),
        (dict(get_openapi_custom=dict, custom_swagger_ui_html=str), 'custom_redoc_html'),
    ],
    ids=['no_module', 'no_openapi', 'no_swagger', 'no_redoc'],
)
def test_startup_openapi_with_an_unfit_custom_module_raises(runs, openapi, monkeypatch, attributes, expected_missing):
    """A module that does not import or lacks a function raises, nothing set up."""
    name = 'tokeo_tests_openapi_missing' if attributes is None else _make_module(monkeypatch, 'tokeo_tests_openapi_unfit', **attributes)
    with NiceguiTest(openapi_custom_module=name, **openapi) as app:
        with pytest.raises(TokeoNiceguiError, match=f"openapi_custom_module '{name}' cannot serve the openapi: .*{expected_missing}"):
            app.nicegui.startup()
    assert nicegui_app.openapi.__func__ is FastAPI.openapi and nicegui_app.openapi_url is None
    assert not runs


@pytest.mark.parametrize('documentation, url', [(None, '/openapi.json'), ('page', None)], ids=['no_documentation', 'no_url'])
def test_startup_openapi_needs_documentation_and_url(runs, openapi, documentation, url):
    """Without openapi_documentation or openapi_url no schema is served."""
    with NiceguiTest(openapi_documentation=documentation, openapi_url=url) as app:
        app.nicegui.startup()
    assert nicegui_app.openapi_url is None and '/openapi.json' not in _get_paths()


# hotload


def test_startup_hotload_dir_switch_wins_over_config(runs, tmp_path):
    """The hotload_dir of the switch wins over the one of the config."""
    (tmp_path / 'config').mkdir()
    (tmp_path / 'switch').mkdir()
    with NiceguiTest(hotload_dir=str(tmp_path / 'config')) as app:
        app.nicegui.startup(hotload=True, hotload_dir=str(tmp_path / 'switch'))
        assert app.nicegui._hotload_dir == str(tmp_path / 'switch')
        app.nicegui.shutdown()
        app.nicegui.startup(hotload=True)
        assert app.nicegui._hotload_dir == str(tmp_path / 'config')


def test_startup_hotload_dir_defaults_to_the_site_dir_of_the_app(runs, tmp_path):
    """Without hotload_dir the site dir of the app package is watched."""
    (tmp_path / 'site').mkdir()
    with NiceguiTest(**ROUTES) as app:
        app._meta.main_dir = str(tmp_path)
        app.nicegui.startup(hotload=True)
        assert app.nicegui._hotload_dir == str(tmp_path / 'site')
        assert app.nicegui._watchdog_observer.is_alive()


@pytest.mark.parametrize('configured', [True, False], ids=['config', 'site'])
def test_startup_hotload_without_the_dir_warns_and_serves(runs, tmp_path, monkeypatch, configured):
    """A missing dir to watch warns, no watchdog runs and nicegui serves anyway."""
    nicegui_config = dict(hotload_dir=str(tmp_path / 'missing')) if configured else {}
    with NiceguiTest(**nicegui_config) as app:
        app._meta.main_dir = str(tmp_path)
        warnings = []
        monkeypatch.setattr(app.log, 'warning', lambda msg, **kw: warnings.append(msg))
        app.nicegui.startup(hotload=True)
        assert app.nicegui._watchdog_observer is None and len(runs) == 1
    expected = tmp_path / 'missing' if configured else tmp_path / 'site'
    assert warnings == [f'Hotload is off, the dir to watch does not exist: {expected}']


def test_hotload_restarts_the_process_after_a_change(runs, tmp_path, no_process_replacement):
    """A changed .py file makes the close of the app replace the process."""
    with NiceguiTest() as app:
        app.nicegui.startup(hotload=True, hotload_dir=str(tmp_path))
        (tmp_path / 'page.py').write_text('changed = True\n')
        assert wait_until(lambda: app.nicegui._watchdog_hotload_requested)
    assert no_process_replacement == ['exit_function', (sys.executable, [sys.executable] + sys.orig_argv[1:])]


def test_hotload_restarts_a_module_as_module(runs, tmp_path, no_process_replacement, monkeypatch):
    """An app started by python -m app.main restarts as module, not as script."""
    monkeypatch.setattr(sys, 'orig_argv', ['python3', '-X', 'utf8', '-m', 'inspire.main', 'nicegui', 'serve'])
    with NiceguiTest() as app:
        app.nicegui.startup(hotload=True, hotload_dir=str(tmp_path))
        (tmp_path / 'page.py').write_text('changed = True\n')
        assert wait_until(lambda: app.nicegui._watchdog_hotload_requested)
    args = [sys.executable, '-X', 'utf8', '-m', 'inspire.main', 'nicegui', 'serve']
    assert no_process_replacement == ['exit_function', (sys.executable, args)]


def test_hotload_without_change_keeps_the_process(runs, tmp_path, no_process_replacement):
    """Without a change the close of the app replaces nothing."""
    with NiceguiTest() as app:
        app.nicegui.startup(hotload=True, hotload_dir=str(tmp_path))
    assert no_process_replacement == []


@pytest.mark.parametrize(
    'event, reported',
    [
        (FileModifiedEvent('/app/page.py'), True),
        (FileCreatedEvent('/app/PAGE.PY'), True),
        (FileMovedEvent('/app/page.tmp', '/app/page.py'), True),
        (FileOpenedEvent('/app/page.py'), False),
        (FileClosedNoWriteEvent('/app/page.py'), False),
        (FileModifiedEvent('/app/.page.py'), False),
        (FileModifiedEvent('/app/~page.py'), False),
        (FileModifiedEvent('/app/notes.txt'), False),
        (FileModifiedEvent('/app/sub/page.py'), True),
        (FileModifiedEvent('/app/sub/.page.py'), False),
        (FileModifiedEvent('/app/sub/~page.py'), False),
    ],
    ids=[
        'modified',
        'created_upper_case',
        'moved',
        'opened',
        'closed',
        'hidden',
        'backup',
        'other_file',
        'sub',
        'sub_hidden',
        'sub_backup',
    ],
)
def test_watchdog_handler_reports_changes_of_included_files(event, reported):
    """Only a real change of an included, not excluded file calls back."""
    calls = []
    handler = TokeoNiceguiWatchdogEventHandler(patterns=['**/*.py'], ignore_patterns=['**/.*', '**/~*'], callback=lambda: calls.append(1))
    handler.dispatch(event)
    assert calls == ([1] if reported else [])


def test_hotload_loop_shuts_nicegui_down_after_the_settle_time(monkeypatch):
    """A change shuts nicegui down once 0.2 s of hotload_settle_seconds passed."""
    shutdowns = []
    monkeypatch.setattr(nicegui_app, 'shutdown', lambda: shutdowns.append(time.monotonic()))
    with NiceguiTest(hotload_interval_seconds=0.01, hotload_settle_seconds=0.2) as app:
        app.nicegui._watchdog_on_event()
        changed_at = time.monotonic()
        asyncio.run(app.nicegui._watch_file_changes())
    (shutdown,) = shutdowns
    assert shutdown - changed_at >= 0.2


# serve


def test_serve_starts_nicegui(runs):
    """nicegui serve runs nicegui once without hotload."""
    with NiceguiTest(['nicegui', 'serve']) as app:
        app.run()
        assert app.nicegui._watchdog_observer is None
    assert len(runs) == 1


def test_serve_hotload_switches(runs, tmp_path):
    """nicegui serve --hotload --hotload-dir watches the given directory."""
    with NiceguiTest(['nicegui', 'serve', '--hotload', '--hotload-dir', str(tmp_path)]) as app:
        app.run()
        assert app.nicegui._hotload_dir == str(tmp_path) and app.nicegui._watchdog_observer.is_alive()
    assert len(runs) == 1


# pages


def test_page_of_the_route_handler_shows_label_and_ux_element():
    """The page / shows its label and the article made by the ux helper."""
    with NiceguiTest(**ROUTES) as app:

        async def visit(simulation):
            user = simulation.user()
            await user.open('/')
            await user.should_see('Hello tokeo')
            await user.should_see('An article by ux')

        NiceguiSimulation(app).run(visit)


def test_api_of_the_route_handler_answers():
    """The api /api/ping of the route handler answers with its json."""
    with NiceguiTest(**ROUTES) as app:

        async def visit(simulation):
            response = await simulation.client.get('/api/ping')
            assert (response.status_code, response.json()) == (200, dict(pong=True))

        NiceguiSimulation(app).run(visit)


# extend


class NiceguiExtendTest(NiceguiTest):
    """A test app that adds the part my to app.nicegui by the extend hook."""

    class Meta:
        hooks = [('tokeo_nicegui_extend', lambda app: app.nicegui.extend('my', ('part', app.nicegui.ux)))]


def test_extend_adds_a_part_and_refuses_a_taken_name():
    """extend adds demo, a taken name like ux raises."""
    with NiceguiTest() as app:
        app.nicegui.extend('demo', 1)
        assert app.nicegui.demo == 1
        with pytest.raises(TokeoNiceguiError, match='app.nicegui.ux exists already'):
            app.nicegui.extend('ux', 2)


def test_extend_hook_runs_once_nicegui_is_set_up():
    """A function of tokeo_nicegui_extend adds its part to the ready app.nicegui."""
    with NiceguiExtendTest() as app:
        assert app.nicegui.my == ('part', app.nicegui.ux)


# ux


def test_ux_outside_a_page_while_nicegui_runs_raises():
    """The ux helper refuses an element outside of a page while nicegui runs."""
    with NiceguiTest() as app:

        async def visit(simulation):
            with pytest.raises(TokeoNiceguiError, match='No active NiceGUI client context found'):
                app.nicegui.ux.article('outside')

        NiceguiSimulation(app).run(visit)


def test_ux_in_the_global_scope_before_nicegui_runs_raises():
    """The ux helper refuses an element in the global scope before ui.run."""
    with NiceguiTest() as app:
        with pytest.raises(TokeoNiceguiError, match='global scope'):
            app.nicegui.ux.article('global')


# pdoc


@pytest.mark.parametrize(
    'source, decorator, params',
    [
        ("@ui.page('/about')", '@ui.page', '"/about"'),
        ("@app.nicegui.ui.page('/')", '@app.nicegui.ui.page', '"/"'),
        ("@fa.get('/api/ping')", '@fa.get', '"/api/ping"'),
        ('@app.nicegui.fastapi_app.post(42)', '@app.nicegui.fastapi_app.post', '42'),
        ('@ui.page(path)', '@ui.page', '...path...'),
    ],
    ids=['ui_page', 'app_page', 'fa_get', 'number', 'name'],
)
def test_pdoc_render_decorator_shows_path_and_docstring(source, decorator, params):
    """The pdoc hook shows the path of a page or api decorator and its docstring."""
    (call,) = ast.parse(f'{source}\ndef f(): pass').body[0].decorator_list
    with NiceguiPdocTest() as app:
        rendered_decorator = tokeo_nicegui_pdoc_render_decorator(app, None, decorator, call.args, call.keywords)
        key = 'nicegui.page' if 'page' in decorator else 'fastapi.' + decorator.rsplit('.', 1)[1]
        assert rendered_decorator == dict(decorator=decorator, params=params, docstring=app.pdoc.find_docstring('decorator', key))
    assert rendered_decorator['docstring']


def test_pdoc_render_decorator_leaves_others_alone():
    """Another decorator is left to the other hooks, without args no params."""
    with NiceguiPdocTest() as app:
        assert tokeo_nicegui_pdoc_render_decorator(app, None, '@app.route', [], {}) is None
        assert tokeo_nicegui_pdoc_render_decorator(app, None, '@ui.page', None, None)['params'] is None
