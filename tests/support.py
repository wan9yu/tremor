"""Shared test helpers."""
import contextlib
import re
import types


@contextlib.contextmanager
def stub_requests(module, get):
    """Swap ``module.requests`` for a stub whose ``get`` is ``get`` for the block.

    Fetchers call ``requests.get`` directly; this replaces it with a callable
    returning a fake response and always restores the real module, so a stub can
    never leak into a later test.
    """
    real = module.requests
    module.requests = types.SimpleNamespace(get=get, RequestException=Exception)
    try:
        yield
    finally:
        module.requests = real


@contextlib.contextmanager
def stub_attr(obj, name, value):
    """Swap ``obj.name`` for ``value`` for the block, then always restore it.

    One stubbing style for the whole suite: a swap that is not restored leaks
    into whatever test runs next, and the failure surfaces far from its cause.
    """
    real = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, real)


def read_text(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


_read = read_text  # short alias used by this module's own helpers below


def docs_const_array(path, name):
    """The set of quoted strings in a ``const NAME=[...]`` array in an HTML/JS
    file — e.g. ``const BLIND=["warming-up","no-spread"];`` yields
    ``{"warming-up", "no-spread"}``.

    A regex, not a JS parse, for the same reason as ``cron_hours`` below:
    imported by stdlib-only lints that install nothing. Returns ``None`` when
    the const is absent, so a caller can tell "not declared" from "declared
    empty" and fail loudly rather than pass vacuously."""
    m = re.search(r'const ' + re.escape(name) + r'\s*=\s*\[([^\]]*)\]', _read(path))
    return None if m is None else set(re.findall(r'"([^"]+)"', m.group(1)))


def cron_hours(path):
    """Every ``cron:`` hour declared in a workflow file, in order.

    Deliberately a regex and not a YAML parse: this helper is imported by the
    pre-collect gate, which may only use the stdlib, and a dependency here
    would fail the daily run before a single row is written.

    Captures the whole hour field and splits comma-separated lists: the daily
    relay's ``7 3,5,7,9,11,13,15,17,18 * * *`` yields all nine attempts, and
    the intraday's ``0 2,8,14,20 * * *`` yields all four samples. A single-hour
    field still yields a one-element list.
    """
    hours = []
    for field in re.findall(r'cron:\s*["\']?\s*\d+\s+([\d,]+)', _read(path)):
        hours.extend(int(h) for h in field.split(","))
    return hours


def workflow_run_steps(path):
    """The text of every ``run:`` block in a workflow file.

    A block scalar (``run: |``) continues until the step dedents; an inline
    value (``run: pip install ...``) is one line, so the step keys that follow
    it are not folded into the returned shell.
    """
    text = _read(path)
    steps, buf, indent = [], None, 0
    for line in text.splitlines():
        stripped = line.strip()
        if buf is not None:
            if stripped and (len(line) - len(line.lstrip())) <= indent:
                steps.append("\n".join(buf))
                buf = None
            else:
                buf.append(line)
                continue
        if stripped.startswith(("- run:", "run:")):
            indent = len(line) - len(line.lstrip())
            remainder = line.split("run:", 1)[1]
            if (remainder.strip()
                    and not remainder.strip().startswith(("|", ">"))):
                steps.append(remainder)
                continue
            buf = [remainder]
    if buf is not None:
        steps.append("\n".join(buf))
    return steps
