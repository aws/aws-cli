# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""pytest plugin loaded into each adequacy run (copied to a temp dir).

It keeps only the items whose test function matches a selected
``(path, qualname)`` key, records each item's outcome, collection errors,
and which ``awscli``/``botocore`` the run imported, and writes them as
JSON to ``$ADEQUACY_RESULT``. Selection comes from
``$ADEQUACY_SELECTION``.
"""

import inspect
import json
import os
import re
import sys

import pytest

_LAST_E_LINE = re.compile(
    r'^E\s+([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt)):\s?(.*)$',
    re.M,
)
_STATE = {
    'selected': {},
    'outcomes': {},
    'collection_errors': {},
    'collected_total': 0,
}
_EXC = {}
# Read once at import: the tests under check may clear or replace
# os.environ.
_SELECTION_PATH = os.environ['ADEQUACY_SELECTION']
_RESULT_PATH = os.environ['ADEQUACY_RESULT']


def _load_keys():
    with open(_SELECTION_PATH) as f:
        data = json.load(f)
    return {(k[0], k[1]) for k in data['keys']}


def _rel(path, root):
    try:
        rel = os.path.relpath(os.path.realpath(path), root)
    except ValueError:
        return ''
    return rel.replace(os.sep, '/')


def _item_keys(item, root):
    keys = set()
    parts = item.nodeid.split('::')
    if len(parts) >= 2:
        name = parts[-1].split('[', 1)[0]
        keys.add((parts[0], '.'.join(parts[1:-1] + [name])))
    obj = getattr(item, 'obj', None)
    func = getattr(obj, '__func__', obj)
    try:
        func = inspect.unwrap(func)
    except Exception:
        pass
    code = getattr(func, '__code__', None)
    qual = getattr(func, '__qualname__', None)
    if code is not None and qual:
        keys.add((_rel(code.co_filename, root), qual))
    return keys


def pytest_collection_modifyitems(session, config, items):
    wanted = _load_keys()
    root = os.path.realpath(str(config.rootpath))
    keep, drop = [], []
    _STATE['collected_total'] = len(items)
    for item in items:
        match = sorted(_item_keys(item, root) & wanted)
        if match:
            keep.append(item)
            _STATE['selected'][item.nodeid] = [list(m) for m in match]
        else:
            drop.append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = keep


def _exc_from_text(text):
    found = _LAST_E_LINE.findall(text or '')
    if found:
        return found[-1][0], found[-1][1]
    return '', ''


def pytest_collectreport(report):
    if report.failed:
        text = str(report.longrepr)
        exc_type, message = _exc_from_text(text)
        path = report.nodeid.split('::')[0]
        _STATE['collection_errors'][path] = {
            'exc_type': exc_type,
            'message': message[:500],
            'longrepr': text[-4000:],
        }


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.failed and call.excinfo is not None:
        _EXC.setdefault(
            item.nodeid,
            (call.excinfo.typename, str(call.excinfo.value)[:500]),
        )


def pytest_runtest_logreport(report):
    rec = _STATE['outcomes'].setdefault(
        report.nodeid,
        {'status': 'passed', 'exc_type': '', 'message': '', 'longrepr': ''},
    )
    if report.failed:
        status = 'failed' if report.when == 'call' else 'error'
        if rec['status'] not in ('failed', 'error'):
            rec['status'] = status
            exc_type, message = _EXC.get(report.nodeid, ('', ''))
            text = str(report.longrepr)
            if not exc_type:
                exc_type, message = _exc_from_text(text)
            rec['exc_type'] = exc_type
            rec['message'] = message
            rec['longrepr'] = text[-4000:]
    elif report.skipped and rec['status'] == 'passed':
        rec['status'] = (
            'xfailed' if hasattr(report, 'wasxfail') else ('skipped')
        )
        rec['message'] = str(report.longrepr)[-500:]


def _module_file(name):
    module = sys.modules.get(name)
    if module is None:
        try:
            module = __import__(name)
        except Exception as e:
            return f'<import failed: {type(e).__name__}: {e}>'
    return os.path.realpath(getattr(module, '__file__', '') or '')


def pytest_sessionfinish(session, exitstatus):
    _STATE['awscli_file'] = _module_file('awscli')
    _STATE['botocore_file'] = _module_file('botocore')
    _STATE['exitstatus'] = int(exitstatus)
    with open(_RESULT_PATH, 'w') as f:
        json.dump(_STATE, f, indent=1, sort_keys=True)
