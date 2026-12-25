"""Helpers every command group shares: output, exit, account and state plumbing.

The two verbosity flags live here as module state because ``main()`` sets them
from the global options and every group reads them afterwards; they are read
through the module (``common._QUIET``) so that a change is seen by the code
that already imported this module.
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import click

from tg_export.auth import AccountManager, validate_account_name
from tg_export.errors import EXIT_FAILURE, EXIT_OK

if TYPE_CHECKING:
    from tg_export.state import ExportState

logger = logging.getLogger(__name__)


# Set by main() from the global --debug flag; used by run_cli() to decide
# whether to show a full traceback or a short message for domain errors.
# Underscored on purpose, unlike the helpers of this module: the flags are
# state of the run, written in one place and read through the module
# (`common._DEBUG`), never imported by name -- an imported copy would keep the
# value it had at import time.
_DEBUG = False

# Set by main() from the global --quiet flag. When True, non-essential status
# and progress messages are suppressed; errors and final summaries still print.
# Underscored for the same reason as `_DEBUG` above -- which is why the two
# stand together: a function used to sit between them, and the reference
# jumped over it.
_QUIET = False


def account_manager() -> AccountManager:
    manager = AccountManager()
    manager.ensure_dirs()
    return manager


def diag(message: str, *, essential: bool = False, **kwargs) -> None:
    """Print a diagnostic / status / error message to stderr.

    stdout is reserved for machine-readable output of query commands
    (list / state show / tg info / tg messages), so everything that is not
    that data -- progress, confirmations, error notices -- goes to stderr.

    Under --quiet only ``essential`` messages (errors, final summaries) are
    printed; routine status/progress lines are suppressed.
    """
    if _QUIET and not essential:
        return
    click.echo(message, err=True, **kwargs)


def error(message: str, **kwargs) -> None:
    """Print a message the user must see even under --quiet.

    Every reason a command refuses to do its job goes through here, so that a
    non-zero exit code is never the only thing the user gets. Marking such
    messages one by one on ``diag`` is not enough: the flag is easy to forget
    exactly where the refusal happens.
    """
    diag(message, essential=True, **kwargs)


def db_rows_line(counts: dict[str, int], label: str = "DB") -> str:
    """The row counts a destructive command is about to remove, as one line.

    Printed by `purge` and by both branches of `state reset --delete-messages`,
    always as an essential line: a prompt whose subject --quiet hid is a prompt
    nobody can answer. The tables come from the count itself, so a table added
    to CHAT_TABLES shows up in the warning without a second edit here.

    `label` names what the numbers are: `purge` prints the same set twice --
    what it is about to delete and what it deleted -- and the reader compares
    the two lines, which only works while they are shaped alike.
    """
    return f"  {label}: " + ", ".join(f"{table}={number}" for table, number in counts.items())


def fail(message: str | None = None, code: int = EXIT_FAILURE) -> NoReturn:
    """Report a refusal and end the command with ``code``.

    One place decides how a command stops, instead of each site pairing its own
    message with its own exception. ``ctx.exit`` is Click's documented way out;
    the class it raises is not part of the public namespace, so reaching for it
    directly tied the code to an implementation detail of the dependency.

    Outside a Click invocation (a helper called straight from a test) there is
    no context to exit, and SystemExit carries the same code.

    Never call this from code running under a broad ``except Exception``: the
    class ``ctx.exit`` raises inherits from RuntimeError, so such a handler
    would turn the exit into an ordinary error and swallow the code. That is
    why refusals live in the command layer, not inside the export loop, where
    broad handlers are the rule.

    NoReturn is part of the contract: both branches raise, and without the
    annotation the code after a call reads as reachable -- `resolve_output`
    went on to load a config file it had just refused over.
    """
    if message:
        error(message)
    ctx = click.get_current_context(silent=True)
    if ctx is not None:
        ctx.exit(code)
    raise SystemExit(code)


def export_exit_code(*, signum: int | None, error_count: int) -> int:
    """Turn the outcome of an export into an exit code.

    An interrupted run outranks a failed one: the signal is what the caller
    asked for, and 128 + signum tells the shell which one arrived.
    """
    if signum:
        return 128 + signum
    return EXIT_FAILURE if error_count else EXIT_OK


# The state database lives inside the output directory, so its name is part of
# the export layout rather than a local detail of any one command.
STATE_DB_NAME = ".tg-export-state.db"


@contextlib.asynccontextmanager
async def connected_api(account_name, *, no_retries: bool = False) -> AsyncIterator[tuple[Any, str]]:
    """Connect to Telegram for one account; yield ``(api, account)``.

    Every command needs the same prologue -- resolve the account, load the
    credentials and the proxy, build TgApi, connect -- and the same guarantee
    that the socket is closed afterwards. Returning a connected object instead
    left that guarantee to a line of docstring.
    """
    from tg_export.api import TgApi

    mgr = account_manager()
    account = mgr.resolve_account(account_name)
    api_id, api_hash = mgr.load_credentials()
    proxy = mgr.load_proxy()
    options = {"no_retries": True} if no_retries else {}
    api = TgApi(mgr.session_path(account), api_id, api_hash, proxy=proxy, **options)
    async with api:
        yield api, account


# The way out of a missing config, named by every command that needs one.
MISSING_CONFIG_HINT = "Create it with: tg-export init --account {account}"


def resolve_output(
    account: str | None,
    config_override: Path | None,
    output_override: Path | None,
    *,
    missing_config_hint: str | None = MISSING_CONFIG_HINT,
) -> tuple[str, Any, Path]:
    """Resolve ``(account, config, output_base)`` from the command options.

    Reported as a failure when the config file is missing: without it there is
    neither an output directory nor a state database to work on. The refusal
    names the way out by default -- it used to be passed by ``run`` alone, and
    the four other commands over a config stopped at the same wall without
    saying what to do next. ``{account}`` in the hint is filled in.
    """
    from tg_export.config import load_config

    mgr = account_manager()
    account = mgr.resolve_account(account)
    config_path = mgr.resolve_config(account, config_override)
    if not config_path.exists():
        error(f"Config not found: {config_path}")
        if missing_config_hint:
            error(missing_config_hint.format(account=account))
        fail()

    cfg = load_config(config_path)
    if output_override:
        output_base = output_override.expanduser()
    else:
        output_base = account_output_dir(Path(cfg.output.path), account)
    return account, cfg, output_base


def account_output_dir(base: Path, account: str) -> Path:
    """Return the export directory of one account under the configured base.

    The documented layout is ``{output.path}/{alias}``: accounts sharing one
    directory would share one state database, and the dedup scan would take a
    neighbour's files for its own. Two shapes are left alone -- a base whose
    last component is already the alias, and a base that already holds an
    export -- because configs written by earlier versions named the account
    directory itself, and appending the alias there would silently restart the
    export in an empty ``{path}/{alias}/{alias}``.
    """
    # The alias reaches the path here as well, and by another road than the
    # session and config file names: those go through validate_account_name,
    # this one did not, so `--account ../elsewhere` wrote outside the base.
    account = validate_account_name(account)
    if base.name == account or (base / STATE_DB_NAME).exists():
        return base
    return base / account


@contextlib.asynccontextmanager
async def opened_state(
    account, config_override, output_override, *, read_only: bool = False
) -> AsyncIterator[tuple[ExportState, Path, str]]:
    """Open the state database of an account; yield ``(state, output_base, account)``.

    A missing database ends the command: every caller of this helper works over
    an export that must already exist. `verify` is the one command for which a
    fresh output directory is not a failure, and it has a helper of its own --
    a boolean flag here used to change the type of what is yielded, so every
    caller was handed a value that might be None and pyright had to be told to
    keep quiet about it project-wide.
    """
    async with _opened_state(
        account, config_override, output_override, required=True, read_only=read_only
    ) as opened:
        state, output_base, resolved = opened
        assert state is not None  # required=True exits instead of yielding None
        yield state, output_base, resolved


@contextlib.asynccontextmanager
async def opened_state_if_any(
    account, config_override, output_override
) -> AsyncIterator[tuple[ExportState | None, Path, str]]:
    """Same, but a missing database yields ``(None, ...)`` instead of exiting."""
    async with _opened_state(
        account, config_override, output_override, required=False, read_only=False
    ) as opened:
        yield opened


@contextlib.asynccontextmanager
async def _opened_state(
    account, config_override, output_override, *, required: bool, read_only: bool
) -> AsyncIterator[tuple[ExportState | None, Path, str]]:
    from tg_export.state import ExportState

    account, _, output_base = resolve_output(account, config_override, output_override)
    state_path = output_base / STATE_DB_NAME

    if not state_path.exists():
        if required:
            fail("No state database found.")
        yield None, output_base, account
        return

    async with ExportState(state_path, read_only=read_only) as state:
        yield state, output_base, account


_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

# Default cut length for message text in `tg messages`; 0 disables the cut.
DEFAULT_MESSAGE_TEXT_LENGTH = 200

# Help for every --account option: one wording, and the command it names is real.
ACCOUNT_HELP = "Account alias (default: the one set by 'account default')"


def over_an_export(func: Callable[..., Any]) -> Callable[..., Any]:
    """The three options of every command that works over an existing export.

    `--account`, `--config` and `--output` were written out at five call sites
    in two modules, and the copies had drifted: `--output` carried
    `default=None` in one module and not in the other, so the same flag left a
    different value behind depending on which command read it.
    """
    options = (
        click.option("--account", default=None, help=ACCOUNT_HELP),
        click.option(
            "--config",
            type=click.Path(exists=True, path_type=Path),
            default=None,
            help="Override config path",
        ),
        click.option(
            "--output",
            type=click.Path(path_type=Path),
            default=None,
            help="Export output directory, overriding the config",
        ),
    )
    for option in reversed(options):
        func = option(func)
    return func


def one_account(positional: str | None, option: str | None) -> str | None:
    """The account of a command that accepts both a positional NAME and --account.

    Two commands took the alias positionally while nine took it as an
    option, so a wrapper passing `--account "$ALIAS"` everywhere failed on
    exactly those two. The positional spelling stays accepted; naming two
    different accounts at once is a usage error rather than a silent choice
    of one of them.
    """
    if positional and option and positional != option:
        raise click.UsageError(
            f"the account is named twice: {positional!r} as NAME and {option!r} as --account"
        )
    return option or positional


# Libraries whose own debug stream would bury ours: telethon logs every MTProto
# packet, aiosqlite every statement. --debug means "show me everything tg-export
# knows", so their level is set independently of ours; LOG_LEVEL=DEBUG:all (or
# --log-level DEBUG:all) is what turns the libraries on as well.
_THIRD_PARTY_LOGGERS = ("telethon", "aiosqlite")
_ALL_SUFFIX = ":ALL"


def resolve_log_level(debug: bool, log_level: str | None) -> tuple[int, bool]:
    """Resolve the effective log level and whether libraries share it.

    Priority (highest first): --debug flag, --log-level flag,
    TG_EXPORT_LOG_LEVEL, LOG_LEVEL, default WARNING. --debug always wins so it
    stays a quick "show me everything" switch regardless of the environment. A
    trailing ``:all`` (``DEBUG:all``) additionally lifts the libraries off
    their WARNING floor.

    Why the namespaced variable comes first: LOG_LEVEL belongs to no one, and
    a value another tool put there (``verbose``, which many accept) failed
    every command of this one -- naming ``--log-level``, which the user never
    passed.
    """
    source = "--log-level"
    raw = log_level or ""
    if not raw:
        for variable in ("TG_EXPORT_LOG_LEVEL", "LOG_LEVEL"):
            value = os.environ.get(variable)
            if value:
                raw, source = value, variable
                break
    include_libraries = raw.strip().upper().endswith(_ALL_SUFFIX)
    if debug:
        return logging.DEBUG, include_libraries
    if not raw:
        return logging.WARNING, False
    name = raw.strip().upper()
    if include_libraries:
        name = name[: -len(_ALL_SUFFIX)]
    if name not in _LOG_LEVELS:
        raise click.BadParameter(
            f"unknown log level {raw!r} (from {source}); expected one of {', '.join(_LOG_LEVELS)}"
            f" (append '{_ALL_SUFFIX.lower()}' to include the libraries)",
            param_hint=source,
        )
    return getattr(logging, name), include_libraries


def quiet_third_party_loggers(level: int, *, include_libraries: bool = False) -> None:
    """Hold third-party loggers at WARNING unless the caller asked for them."""
    for name in _THIRD_PARTY_LOGGERS:
        logging.getLogger(name).setLevel(level if include_libraries else max(level, logging.WARNING))
