"""Keep pywebview 6.2.1's Qt JS bridge compatible with the app's strict CSP."""

import re
from contextlib import contextmanager
from functools import wraps
from importlib.metadata import version


# Upstream generates wrappers using new Function() even though the only value
# that varies is the exposed method's name. A lexical closure does the same
# job without compiling strings; keep the rest of the upstream bridge intact.
_DYNAMIC_WRAPPER = re.compile(
    r"nestedObject\[functionName\] = new Function\(\s*"
    r"sanitize_params\(params\),\s*funcBody\s*\);"
)
_STATIC_WRAPPER = """nestedObject[functionName] = (function (name) {
        return function () {
          var args = Array.prototype.slice.call(arguments);
          var id = (Math.random() + "").substring(2);
          var bridge = window.pywebview;
          var pending = new Promise(function (resolve, reject) {
            bridge._checkValue(name, resolve, reject, id);
          });
          bridge._jsApiCallback(name, args, id);
          return pending;
        };
      })(funcName);"""
# Upstream also wraps reply expressions in eval(). Only these fire-and-forget
# replies need run_js; leave arbitrary evaluate_js calls and callbacks alone.
_BRIDGE_REPLY = re.compile(
    r'^window\.pywebview\._returnValuesCallbacks\["[a-zA-Z_][\w.]*"\]\["[0-9e+.-]+"\]\('
)


def _patch_api_script(source):
    result, replacements = _DYNAMIC_WRAPPER.subn(_STATIC_WRAPPER, source)
    if replacements != 1:
        raise RuntimeError("Unsupported pywebview Qt bridge script; recheck the CSP compatibility adapter.")
    return result


@contextmanager
def qt_csp_bridge(window):
    """Enable the compatibility shim for just this application's Qt window."""
    from webview import util

    if version("pywebview") != "6.2.1":
        raise RuntimeError("The Linux WebView adapter expects pywebview 6.2.1.")
    original_loader = util.load_js_files
    original_evaluate = window.evaluate_js

    @wraps(original_loader)
    def load_js_files(candidate, platform):
        source, finish = original_loader(candidate, platform)
        if candidate is window and platform == "qtwebengine":
            source = _patch_api_script(source)
        return source, finish

    @wraps(original_evaluate)
    def evaluate_js(script, callback=None):
        if callback is None and _BRIDGE_REPLY.match(script):
            return window.run_js(script)
        return original_evaluate(script, callback)

    util.load_js_files = load_js_files
    window.evaluate_js = evaluate_js
    try:
        yield
    finally:
        util.load_js_files = original_loader
        window.evaluate_js = original_evaluate
