"""
Tests for the packages of the repository: tokeo, tokeo-base, tokeo-smtpd and
tokeo-pocketbase carry the same version, set by ```make version```, tokeo-diskcache
the version of DiskCache it is taken from. tokeo-base, tokeo-smtpd, tokeo-pocketbase
and tokeo-diskcache import only what their own package provides, so each one
works without the rest of tokeo, and tokeo-diskcache never imports pickle.
The modules fundi copies into its wasm guest import only the standard library
and each other.
"""

import os
import ast
import sys
import tomllib

import pytest

from tokeo.core.version import get_version
from tests.utils import ROOT_DIR

# the imports a package may use besides the standard library; tokeo-base
# imports cryptography only to create a certificate, setproctitle only when it
# is installed
ALLOWED = {
    'tokeo-base': ('tokeo.core.exc', 'tokeo.core.utils', 'cryptography', 'setproctitle'),
    'tokeo-smtpd': ('tokeo.core.exc', 'tokeo.core.utils', 'tokeo.core.smtpd'),
    'tokeo-pocketbase': ('tokeo.core.exc', 'tokeo.core.utils', 'tokeo.core.pocketbase', 'httpx2'),
    'tokeo-diskcache': ('tokeo.core.diskcache',),
}

# the modules that can run code while they load data
UNSAFE = ('pickle', 'pickletools', 'marshal', 'shelve')


def _read_pyproject(package):
    # the parsed pyproject.toml of a package directory
    with open(os.path.join(ROOT_DIR, package, 'pyproject.toml'), 'rb') as f:
        return tomllib.load(f)


def _collect_imports(package):
    # (file, module) of every absolute import in the sources of a package
    for sub_dir, _, files in os.walk(os.path.join(ROOT_DIR, package, 'tokeo')):
        for name in files:
            if not name.endswith('.py'):
                continue
            path = os.path.join(sub_dir, name)
            with open(path, encoding='utf-8') as f:
                tree = ast.parse(f.read(), path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        yield path, alias.name
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    yield path, node.module


def _allowed(module, allowed_modules):
    # a module of the standard library or of the allowed ones
    if module.split('.')[0] in sys.stdlib_module_names:
        return True
    return any(module == entry or module.startswith(entry + '.') for entry in allowed_modules)


def test_all_packages_carry_the_version_of_tokeo():
    """tokeo-base, tokeo-smtpd and tokeo-pocketbase have the version of tokeo."""
    version = get_version()
    assert _read_pyproject('tokeo-base')['project']['version'] == version
    assert _read_pyproject('tokeo-smtpd')['project']['version'] == version
    assert _read_pyproject('tokeo-pocketbase')['project']['version'] == version


def test_all_packages_pin_each_other_by_the_version_of_tokeo():
    """tokeo-base is pinned by all, tokeo-smtpd and -pocketbase by tokeo dev."""
    version = get_version()
    tokeo = _read_pyproject('.')['project']
    assert f'tokeo-base=={version}' in tokeo['dependencies']
    assert f'tokeo-smtpd=={version}' in tokeo['optional-dependencies']['dev']
    assert f'tokeo-pocketbase=={version}' in tokeo['optional-dependencies']['dev']
    assert _read_pyproject('tokeo-smtpd')['project']['dependencies'] == [f'tokeo-base=={version}']
    assert f'tokeo-base=={version}' in _read_pyproject('tokeo-pocketbase')['project']['dependencies']


def test_tokeo_pins_tokeo_diskcache_by_its_own_version():
    """tokeo dev requires tokeo-diskcache in the version of its pyproject."""
    version = _read_pyproject('tokeo-diskcache')['project']['version']
    assert f'tokeo-diskcache=={version}' in _read_pyproject('.')['project']['optional-dependencies']['dev']


@pytest.mark.parametrize('package', sorted(ALLOWED))
def test_a_package_imports_only_its_own_parts(package):
    """Besides the standard library a package imports only the allowed modules."""
    found = [
        f'{os.path.relpath(path, ROOT_DIR)}: {module}'
        for path, module in _collect_imports(package)
        if not _allowed(module, ALLOWED[package])
    ]
    assert found == []


def test_tokeo_diskcache_never_imports_pickle():
    """No module of tokeo-diskcache imports pickle or another unsafe loader."""
    found = [
        f'{os.path.relpath(path, ROOT_DIR)}: {module}'
        for path, module in _collect_imports('tokeo-diskcache')
        if module.split('.')[0] in UNSAFE
    ]
    assert found == []


# the base utils fundi copies into its wasm guest, next to each other
WASM_GUEST_UTIL_MODULES = ('date', 'date_compat', 'json')


@pytest.mark.parametrize('module', WASM_GUEST_UTIL_MODULES)
def test_the_wasm_guest_utils_import_only_the_stdlib_or_each_other(module):
    """date, date_compat and json of tokeo-base import the stdlib or each other."""
    path = os.path.join(ROOT_DIR, 'tokeo-base', 'tokeo', 'core', 'utils', f'{module}.py')
    with open(path, encoding='utf-8') as f:
        tree = ast.parse(f.read(), path)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names if alias.name.split('.')[0] not in sys.stdlib_module_names]
        elif isinstance(node, ast.ImportFrom) and node.level:
            names = [node.module] if node.module else [a.name for a in node.names]
            found += [name for name in names if name not in WASM_GUEST_UTIL_MODULES]
        elif isinstance(node, ast.ImportFrom) and node.module.split('.')[0] not in sys.stdlib_module_names:
            found.append(node.module)
    assert found == []
