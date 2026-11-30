"""
`pyTermite` command line interface and REPL utilities.

Provides a Click-based CLI for discovering, connecting to and controlling
multiple GoPro devices. Includes an interactive REPL for repeated commands.
"""

#  Copyright (c) 2026 by Lukas Behammer, Patrick Braun, Jonas Rostan
#  University of Augsburg
#  Department of Computer Science
#  Chair of Informatics for Medical Technology
#
#  SPDX-License-Identifier: BSD-3-Clause

import asyncio
import atexit
import enum
import json
import logging
import multiprocessing
import os
import shlex
import time
from multiprocessing import Event, Process
from multiprocessing.synchronize import Event as SyncEvent
from pathlib import Path
from typing import Any

import click
import sounddevice
import structlog
from click.shell_completion import get_completion_class
from click_help_colors import HelpColorsGroup
from open_gopro.models.constants import StatusId
from tabulate import tabulate

from pytermite.commands import camera_shutter
from pytermite.config import PYTERMITE_LOG_LEVEL, resolve_config_path
from pytermite.connection import (
    COHN_DB,
    WiredConnection,
    WirelessConnection,
    close_gopros,
    connect_gopros,
    connect_gopros_cohn,
    connect_gopros_wireless,
    create_cohn_gopros,
    create_wired_gopros,
    create_wireless_gopros,
    load_cohn_identifiers,
    make_gopro_request,
    scan_for_gopros,
)
from pytermite.fetch_data import fetch_filenames, fetch_recorded
from pytermite.lineartimecode import (
    LTCGenerator,
)
from pytermite.preview_stream import PreviewStream
from pytermite.utils import (
    _load_bundled_json,
    load_serial_numbers_from_json,
    parse_setting,
    parse_status,
    serializable_connections,
)

os.environ["LANG"] = "en_US"

LOG_LEVEL = PYTERMITE_LOG_LEVEL
CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}
GOPROS: dict[str, WiredConnection] = {}
BLES: dict[str, WirelessConnection] = {}
COHN: dict[str, WirelessConnection] = {}
CONNECTED_GOPROS: set[WiredConnection | WirelessConnection] = set()
KEEP_OPEN = False
PREVIEW_PROCESS: tuple[Process, SyncEvent] | None = None


class _LineContinue(enum.StrEnum):
    """Special return values for to control REPL flow."""

    CONTINUE = "continue"
    BREAK = "break"


structlog.configure(
    wrapper_class=structlog.make_filtering_bound_logger(PYTERMITE_LOG_LEVEL),
)
logger = structlog.get_logger()


def _setup_history() -> None:
    """
    Try to enable readline history and persist it in the user's home dir.

    Silently ignore failures.
    """
    try:
        import readline  # optional: enables convenient command-line editing and history

        try:
            histfile = resolve_config_path(
                "PYTERMITE_HISTORY_PATH",
                default_filename=".history",
            )
            histfile.parent.mkdir(parents=True, exist_ok=True)
            try:
                readline.read_history_file(str(histfile))
            except Exception:
                # ignore history read errors
                logger.warning(
                    "Failed to read history file; starting with empty history",
                    file=str(histfile),
                )

            def _save_hist() -> None:
                try:
                    readline.write_history_file(str(histfile))
                except Exception:
                    logger.warning(
                        "Failed to write history file on exit",
                        file=str(histfile),
                    )

            atexit.register(_save_hist)
        except Exception:
            logger.warning(
                "Failed to set up history file; command history will not be saved",
            )
    except Exception:
        logger.warning(
            "Failed to import readline; command history will not be available",
        )


def _check_line(line: str, ctx: click.Context) -> str | None:
    """
    Check if the input line is a special command that should be handled directly.

    Parameters
    ----------
    line : str
        The input line to check.
    ctx : click.Context
        Click context used to provide help text inside the REPL.

    Returns
    -------
    str | None
        LineContinue.CONTINUE if the line was handled and the REPL should continue,
        LineContinue.BREAK if the line was handled and the REPL should exit,
        or None if the line should be processed as a normal command.
    """
    if not line:
        return _LineContinue.CONTINUE

    if line == "help":
        click.echo(ctx.get_help())
        return _LineContinue.CONTINUE

    if line in ("exit", "quit"):
        return _LineContinue.BREAK

    # allow running shell-style comments
    if line.startswith("#"):
        return _LineContinue.CONTINUE

    return None


def _find_option(params: list[click.Parameter], token: str) -> click.Option | None:
    """
    Find the option matching a command line token.

    Parameters
    ----------
    params : list[click.Parameter]
        Parameters of the command to search.
    token : str
        Command line token, e.g. ``--serials``.

    Returns
    -------
    click.Option | None
        Matching option or None if no option uses the token.
    """
    for param in params:
        if isinstance(param, click.Option) and (
            token in param.opts or token in param.secondary_opts
        ):
            return param
    return None


def _get_completion_candidates(group: click.Group, line: str, text: str) -> list[str]:
    """
    Compute tab completion candidates for the REPL.

    Parameters
    ----------
    group : click.Group
        Root command group whose subcommands are completed.
    line : str
        Input line up to the cursor.
    text : str
        Partial word under the cursor (suffix of ``line``).

    Returns
    -------
    list[str]
        Sorted candidates starting with ``text``.
    """
    completed = line[: len(line) - len(text)].split()

    if not completed:
        names = [*group.commands, "help", "exit", "quit"]
        return sorted(name for name in names if name.startswith(text))

    command = group.commands.get(completed[0])
    if command is None:
        return []
    params = command.params

    # The previous token is an option expecting a value: complete its choices.
    if len(completed) > 1:
        option = _find_option(params, completed[-1])
        if option is not None and not option.is_flag:
            return _choice_matches(option.type, text)

    if text.startswith("-"):
        options = [
            opt
            for param in params
            if isinstance(param, click.Option)
            for opt in (*param.opts, *param.secondary_opts)
        ]
        return sorted(opt for opt in options if opt.startswith(text))

    # Determine which positional argument the cursor is currently filling.
    positional_index = 0
    i = 1
    while i < len(completed):
        token = completed[i]
        if token.startswith("-"):
            option = _find_option(params, token)
            if option is not None and not option.is_flag:
                i += 1  # skip the option's value
        else:
            positional_index += 1
        i += 1

    arguments = [p for p in params if isinstance(p, click.Argument)]
    if positional_index < len(arguments):
        return _choice_matches(arguments[positional_index].type, text)
    return []


def _choice_matches(param_type: click.ParamType, text: str) -> list[str]:
    """
    Return the choices of a ``click.Choice`` type that start with ``text``.

    Parameters
    ----------
    param_type : click.ParamType
        Type of the parameter being completed.
    text : str
        Partial value typed so far.

    Returns
    -------
    list[str]
        Matching choices, or an empty list if the type is not a ``click.Choice``.
    """
    if not isinstance(param_type, click.Choice):
        return []
    return sorted(str(c) for c in param_type.choices if str(c).startswith(text))


def _setup_completion(ctx: click.Context) -> None:
    """
    Enable tab completion of commands, options and choices in the REPL.

    Silently ignore failures, as readline is optional.

    Parameters
    ----------
    ctx : click.Context
        Click context whose root command provides the completion candidates.
    """
    try:
        import readline  # optional: enables tab completion
    except ImportError:
        logger.warning(
            "Failed to import readline; tab completion will not be available"
        )
        return

    group = ctx.find_root().command
    if not isinstance(group, click.Group):
        return
    matches: list[str] = []

    def _completer(text: str, state: int) -> str | None:
        """
        Compute tab completion candidates for the REPL.

        Parameters
        ----------
        text : str
            Partial word under the cursor.
        state : int
            Index of the candidate to return.

        Returns
        -------
        str | None
            The candidate at the given index, or None if there are no more candidates.
        """
        nonlocal matches
        if state == 0:
            line = readline.get_line_buffer()[: readline.get_endidx()]
            matches = _get_completion_candidates(group, line, text)
        return matches[state] if state < len(matches) else None

    readline.set_completer_delims(" \t\n")
    readline.set_completer(_completer)
    if "libedit" in (readline.__doc__ or ""):  # macOS libedit
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")


def _run_repl(ctx: click.Context) -> None:
    """
    Run the interactive REPL.

    Parameters
    ----------
    ctx : click.Context
        Click context used to provide help text and program name inside the REPL.
    """
    log = logger.bind(command="shell")
    log.debug("Entering interactive shell")
    info_str = "Starting interactive shell; type 'help' or 'exit' to leave."
    click.echo(info_str)

    # Try to initialise command history support.
    _setup_history()
    _setup_completion(ctx)

    prompt = "pytermite> "

    while True:
        try:
            line = input(prompt)
        except (EOFError, KeyboardInterrupt):
            # Ctrl-D or Ctrl-C -> exit the shell
            click.echo()
            break

        line = (line or "").strip()
        if _check_line(line, ctx) == _LineContinue.CONTINUE:
            continue
        if _check_line(line, ctx) == _LineContinue.BREAK:
            break

        try:
            args = shlex.split(line)
        except ValueError as e:
            log.error("Failed to parse input", error=str(e))
            continue

        # Dispatch the parsed args back into the click CLI. Use standalone_mode=False
        # so that click doesn't call sys.exit(). Handle SystemExit to avoid breaking
        # the REPL.
        try:
            cli.main(args=args, prog_name=ctx.info_name, standalone_mode=False)
        except SystemExit:
            # Commands may call sys.exit(); ignore and continue the REPL.
            continue
        except click.UsageError:
            click.echo(info_str)
            continue
        except Exception as e:
            log.exception("Error while executing command", error=str(e))

    log.debug("Leaving interactive shell")


@click.group(
    context_settings=CONTEXT_SETTINGS,
    invoke_without_command=True,
    cls=HelpColorsGroup,
    help_headers_color="magenta",
    help_options_color="cyan",
)
@click.option(
    "--interactive",
    "-i",
    is_flag=True,
    help="After running a command, keep the process open and enter the interactive "
    "shell.",
)
@click.version_option(None, "-V", "--version")
@click.option("--verbose", "-v", is_flag=True, help="Show debug statements.")
@click.pass_context
def cli(
    ctx: click.Context, interactive: bool, verbose: bool
) -> None:  # numpydoc ignore=GL03
    """
    `pyTermite` CLI - Control multiple GoPro cameras via USB connection.

    When invoked without a subcommand this CLI will enter an interactive REPL
    allowing multiple commands to be executed without exiting the process.
    If started with --interactive the CLI will stay open after running a
    subcommand and drop into the interactive REPL.

    \f

    Parameters
    ----------
    ctx : click.Context
        Click context used to provide help text and program name inside the REPL.
    interactive : bool
        Whether to keep the process open and enter the interactive shell after
        running a command.
    verbose : bool
        Whether to show debug statements.
    """
    # Configure log level
    global LOG_LEVEL
    if verbose:
        LOG_LEVEL = logging.DEBUG
    else:
        LOG_LEVEL = logging.INFO
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(LOG_LEVEL),
    )

    # Store the interactive preference globally so individual commands can
    # decide whether to drop into the REPL after finishing.
    global KEEP_OPEN
    KEEP_OPEN = bool(interactive)

    # If a subcommand was supplied, let click dispatch normally.
    if ctx.invoked_subcommand is not None:
        return

    # No subcommand: start the interactive REPL.
    _run_repl(ctx)


@cli.command()
@click.option(
    "--timeout",
    "-t",
    type=int,
    default=10,
    show_default=True,
    help="Time to wait for GoPro devices to be discovered (in seconds).",
    metavar="<int>",
)
@click.option(
    "--bluetooth",
    "-bt",
    is_flag=True,
    default=False,
    show_default=True,
    help="Search for GoPro devices via Bluetooth Low Energy (BLE) in addition to USB .",
)
def scan(timeout: int, bluetooth: bool) -> None:  # numpydoc ignore=GL03
    """
    Discover GoPro devices via USB and mDNS and Bluetooth.

    \f

    Parameters
    ----------
    timeout : int
        How long to wait for discovery in seconds.
    bluetooth : bool
        Whether to search for devices via Bluetooth Low Energy.
    """
    if bluetooth and os.getenv("PYTERMITE_BLUETOOTH_AVAILABLE") == "false":
        logger.warning("Bluetooth is not available. Skipping BLE discovery.")
        bluetooth = False
    asyncio.run(scan_for_gopros(waiting_time=timeout, bluetooth=bluetooth))
    if KEEP_OPEN:
        _run_repl(click.get_current_context())


@cli.command()
@click.option(
    "--auto",
    is_flag=True,
    show_default=True,
    help="Automatically connect to all discovered GoPro cameras.",
)
@click.option(
    "--serials",
    "-s",
    help="Serial numbers of GoPro cameras to connect to. Separated by commas.",
    envvar="PYTERMITE_SERIALS",
    show_envvar=True,
    metavar="<str>",
)
@click.option(
    "--ble",
    "-b",
    help="BLE names of GoPro cameras to connect to. Separated by commas.",
    envvar="PYTERMITE_BLES",
    show_envvar=True,
    metavar="<str>",
)
@click.option(
    "--cohn",
    "-c",
    is_flag=True,
    default=False,
    help="Using provisioned COHN devices only.",
    envvar="PYTERMITE_COHN",
    show_envvar=True,
)
@click.option(
    "--serials-file",
    "-f",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to a file containing serial numbers of GoPro cameras to connect to, "
    "JSON format.",
    envvar="PYTERMITE_SERIALS_PATH",
    show_envvar=True,
    metavar="<str>",
)
def connect(
    auto: bool,
    serials: str | None,
    serials_file: str | None,
    ble: str | None,
    cohn: bool,
    cohn_db: Path = COHN_DB,
) -> None:  # numpydoc ignore=GL03
    """
    Connect to one or more GoPro devices using the selected discovery method.

    \f

    Parameters
    ----------
    auto : bool
        When True, automatically discover and connect to all devices.
    serials : str | None
        Comma-separated serials provided on the command-line.
    serials_file : str | None
        Path to a JSON file containing serials.
    ble : str | None
        Comma-separated BLE names provided on the command-line.
    cohn : bool
        When True, only connect to COHN provisioned devices.
    cohn_db : str
        Path to the COHN credential database.
    """
    global GOPROS
    global BLES
    global COHN
    log = logger.bind(command="connect")
    serial_numbers: dict[str, str] | set[str] | None = None
    ble_names: dict[str, str] | set[str] | None = None
    cohn_identifiers: set[str] = set()
    cohn_db = Path(cohn_db)
    if auto:
        log = log.bind(option="auto")
        log.info("Searching for connected GoPro cameras via USB connection...")
        serial_numbers, _ = asyncio.run(
            scan_for_gopros(waiting_time=10, bluetooth=False, usb=True)
        )

        # load cohn database
        log.info("Searching for COHN provisioned GoPro cameras in database...")
        cohn_identifiers = load_cohn_identifiers(cohn_db)

        if cohn_identifiers:
            log.info(
                "Found cameras already provisioned for COHN. Connecting via network...",
                count=len(cohn_identifiers),
                identifiers=sorted(cohn_identifiers),
            )

        # bluetooth discovery
        log.info("Searching for GoPro cameras via BLE connection...")
        _, discovered_ble = asyncio.run(
            scan_for_gopros(waiting_time=10, bluetooth=True, usb=False)
        )
        ble_names = discovered_ble - cohn_identifiers
        skipped = discovered_ble & cohn_identifiers
        if serial_numbers not in (None, set()):
            ble_names = ble_names - {sn[-4:] for sn in serial_numbers}
            skipped = skipped & {sn[-4:] for sn in serial_numbers}

        if skipped:
            log.info(
                "Skipping BLE provisioning for cameras already provisioned for COHN",
                identifiers=sorted(skipped),
            )
    elif serials:
        log = log.bind(option="serials")
        log.info("Using provided serial numbers to connect to GoPro cameras...")
        serial_numbers = {s.strip() for s in serials.split(",")}
    elif serials_file:
        log = log.bind(option="serials_file")
        serials_path = Path(serials_file)
        if not serials_path.exists():
            log.warning(
                "Serials file does not exist; continuing without "
                "preconfigured serials.",
                file=str(serials_path),
            )
            serial_numbers = {}
        else:
            log.info(
                "Loading serial numbers from provided file to connect to "
                "GoPro cameras...",
            )
            serial_numbers = load_serial_numbers_from_json(serials_path)
    elif ble:
        log = log.bind(option="ble")
        log.info("Using provided ble names to connect to GoPro cameras...")
        ble_names = {n.strip() for n in ble.split(",")}
    elif cohn:
        log = log.bind(option="cohn")
        log.info("Using just provisioned COHN devices...")
        # load cohn database
        cohn_identifiers = load_cohn_identifiers(cohn_db)

        if cohn_identifiers:
            log.info(
                "Found cameras already provisioned for COHN; connecting "
                "directly without BLE...",
                count=len(cohn_identifiers),
                identifiers=sorted(cohn_identifiers),
            )
    else:
        raise click.UsageError(
            "Please specify a connection method: --auto, --serials, --ble, --cohn or "
            "--serials-file.",
        )
    if serial_numbers:
        log.debug("Serial numbers to connect to: %s", serial_numbers)
    else:
        serial_numbers = set()
        for gp in GOPROS.values():
            if isinstance(gp, WiredConnection):
                if gp.serial is not None:
                    serial_numbers.add(gp.serial)
        log.debug("Serial numbers to connect to: %s", serial_numbers)

    if ble_names:
        log.debug("BLE names to connect to: %s", ble_names)
    else:
        ble_names = set()
        for gpw in BLES.values():
            if isinstance(gpw, WirelessConnection):
                if gpw.identifier is not None:
                    ble_names.add(gpw.identifier)

    if cohn_identifiers:
        log.info("COHN identifiers to connect to: %s", cohn_identifiers)

    log.info(f"Using USB: {serial_numbers if serial_numbers else 'None'}")
    log.info(f"Using BLE: {ble_names if ble_names else 'None'}")
    log.info(f"Using COHN: {cohn_identifiers if cohn_identifiers else 'None'}")

    GOPROS = create_wired_gopros(gopro_serials=serial_numbers)
    BLES = create_wireless_gopros(gopro_names=ble_names)
    # cohn_db
    COHN = create_cohn_gopros(identifiers=cohn_identifiers, cohn_db_path=cohn_db)
    asyncio.run(_connect_to_gopros())
    failed = {**GOPROS, **BLES, **COHN}
    if failed:
        log.warning(
            f"Failed to connect to {len(failed)} of "
            f"{len(GOPROS) + len(BLES) + len(COHN) + len(CONNECTED_GOPROS)} "
            f"requested camera(s): "
            f"{sorted(failed)}"
        )
    if CONNECTED_GOPROS:
        log.info(f"Connected to {len(CONNECTED_GOPROS)} GoPro camera(s)")
    else:
        log.error("Failed to connect to any requested GoPro cameras")
    # When running inside the interactive shell the process will stay alive
    # and the user can call `disconnect` from the same shell. If invoked
    # directly from a single-shot process the CLI will exit as before.
    if KEEP_OPEN:
        _run_repl(click.get_current_context())


async def _connect_to_gopros() -> None:
    """
    Connect to all GoPro objects stored in the global mappings.

    All GoPro objects are stored in ``CONNECTED_GOPROS``.
    """
    global GOPROS, BLES, COHN, CONNECTED_GOPROS

    def _remove_connected(
        mapping: dict[str, WiredConnection] | dict[str, WirelessConnection],
        connected: WiredConnection | WirelessConnection,
    ) -> None:
        """
        Remove a connection from a mapping of connections.

        Parameters
        ----------
        mapping : dict
            Mapping of keys to connections to remove the connection from.
        connected : WiredConnection or WirelessConnection
            Connection to remove.
        """
        # Remove by object identity because mapping keys can be camera names,
        # serials, or identifiers depending on how the connection was created.
        for key, value in mapping.items():
            if value is connected:
                _ = mapping.pop(key, None)
                break

    connected_cohn: list[WirelessConnection] = []
    async for gopro_cohn in connect_gopros_cohn(gopros=COHN):
        CONNECTED_GOPROS.add(gopro_cohn)
        connected_cohn.append(gopro_cohn)
    for gopro_cohn in connected_cohn:
        _remove_connected(COHN, gopro_cohn)

    connected_wired: list[WiredConnection] = []
    async for gopro in connect_gopros(gopros=GOPROS):
        CONNECTED_GOPROS.add(gopro)
        connected_wired.append(gopro)
    for gopro in connected_wired:
        _remove_connected(GOPROS, gopro)

    ssid = os.getenv("PYTERMITE_COHN_SSID")
    password = os.getenv("PYTERMITE_COHN_PASSWORD")
    if ssid and password:
        connected_wireless: list[WirelessConnection] = []
        async for gopro_wireless in connect_gopros_wireless(
            gopros=BLES,
            ssid=ssid,
            password=password,
        ):
            CONNECTED_GOPROS.add(gopro_wireless)
            connected_wireless.append(gopro_wireless)
        for gopro_wireless in connected_wireless:
            _remove_connected(BLES, gopro_wireless)
    elif BLES:
        logger.warning(
            "Skipping wireless/BLE provisioning because the required environment "
            "variables are not set: PYTERMITE_COHN_SSID and "
            "PYTERMITE_COHN_PASSWORD."
        )


@cli.command()
def list_connected() -> None:
    """List connected GoPros."""
    log = logger.bind(command="list_connected")
    log.debug("Listing connected GoPro cameras")
    global CONNECTED_GOPROS
    for gopro in CONNECTED_GOPROS:
        # check connection and retrieve information
        try:
            state = asyncio.run(gopro.http_command.get_camera_state())
            battery = state.data.get(StatusId.INTERNAL_BATTERY_PERCENTAGE, "Unknown")

            print("GoPro: ", gopro.identifier, "\tBattery: ", battery)

        except Exception as e:
            log.warning(
                f"Error occurred while fetching state for {gopro.identifier}: {e}"
            )
            continue


@cli.command()
def disconnect() -> None:
    """
    Disconnect from all connected GoPro cameras.

    This will gracefully close each connection stored in the global ``GOPROS``
    mapping.
    """
    log = logger.bind(command="disconnect")
    log.info("Disconnecting from all connected GoPro cameras")
    global CONNECTED_GOPROS
    asyncio.run(close_gopros(gopros=CONNECTED_GOPROS))
    CONNECTED_GOPROS = set()
    if KEEP_OPEN:
        _run_repl(click.get_current_context())


LTC_PROCESS: tuple[Process, SyncEvent] | None = None


@cli.command()
@click.option(
    "--no-timecode",
    "-nt",
    is_flag=True,
    show_default=False,
    help="Deactivate the use of linear timecode",
)
@click.argument("action", type=click.Choice(["start", "stop"]))
@click.pass_context
def record(
    ctx: click.Context, action: str, no_timecode: bool
) -> None:  # numpydoc ignore=GL03
    """
    Start or stop recording on all currently connected GoPro cameras.

    \f

    Parameters
    ----------
    ctx : click.Context
        Click context used to run timecode generator.
    action : {"start", "stop"}
        Whether to start or stop recording.
    no_timecode : bool
        Flag to suppress timecode activation.
    """
    log = logger.bind(command="record")
    global CONNECTED_GOPROS
    global LTC_PROCESS
    try:
        if not no_timecode and LTC_PROCESS is None and action == "start":
            ctx.invoke(generate_timecode, action=action)
        elif no_timecode and LTC_PROCESS is not None:
            log.warning("Provided no-timecode flag, but timecode already running")

        asyncio.run(camera_shutter(CONNECTED_GOPROS, action))
        if action == "stop":
            fetch_process = Process(
                target=fetch_filenames,
                args=(CONNECTED_GOPROS,),
                daemon=False,
            )
            fetch_process.start()
    except RuntimeError as e:
        log.error("Failed to execute record action", error=str(e))
    if KEEP_OPEN:
        _run_repl(click.get_current_context())


@cli.command()
@click.option(
    "--kind",
    type=click.Choice(["all", "input", "output"]),
    default="all",
    show_default=True,
    help="Only show input or output devices.",
)
def list_audio_devices(kind: str) -> None:
    """
    List available audio devices.

    The printed index can be passed to ``generate-timecode --device``.

    Parameters
    ----------
    kind : str
        Restrict the listing to ``input`` or ``output`` devices.
    """
    log = logger.bind(command="list_audio_devices")
    try:
        devices = sounddevice.query_devices()
        default_in, default_out = sounddevice.default.device
    except sounddevice.PortAudioError as e:
        log.error(f"Could not query audio devices: {e}")
        return

    rows = []
    for device in devices:
        n_in = device["max_input_channels"]
        n_out = device["max_output_channels"]
        if (kind == "input" and n_in == 0) or (kind == "output" and n_out == 0):
            continue
        index = device["index"]
        default = ",".join(
            name
            for name, default_index in (("in", default_in), ("out", default_out))
            if index == default_index
        )
        rows.append(
            [index, device["name"], n_in, n_out, device["default_samplerate"], default]
        )
    if not rows:
        print("No audio devices found.")
        return
    print(
        tabulate(
            rows,
            headers=["Index", "Name", "In", "Out", "Sample rate", "Default"],
        )
    )


@cli.command()
@click.option("--device", default=None, type=int)
@click.option("--fps", default=50, type=int)
@click.option("--sample_rate", default=48000, type=int)
@click.option(
    "--duration",
    default=None,
    type=int,
    help="Duration in seconds for the jamsync action.",
)
@click.option("--no_system_time", is_flag=True, show_default=False)
@click.argument("action", type=click.Choice(["start", "stop", "jamsync"]))
def generate_timecode(  # numpydoc ignore=GL03
    action: str,
    device: int | None,
    fps: int,
    sample_rate: int,
    duration: int | None,
    no_system_time: bool,
) -> None:
    """
    Start or stop timecode generation, or run a timed jamsync.

    \f

    Parameters
    ----------
    action : {"start", "stop", "jamsync"}
        Whether to start or stop generation, or run generation for a fixed
        number of seconds (jamsync).
    device : int, optional
        Sounddevice id of the device used to output the generated timecode.
        Defaults to the current system default.
    fps : int, default: 50
        Timecode standard used for the available fps settings.
    sample_rate : int, default: 48000
        Sample rate for the output stream.
    duration : int, optional
        Number of seconds to run generation for when action is "jamsync".
    no_system_time: bool
        Flag to suppress use of system time as ltc start time
    """
    log = logger.bind(command="generate_timecode")
    global LTC_PROCESS
    if duration is not None and action != "jamsync":
        log.warning(
            "--duration is only used with the jamsync action, "
            f"ignoring it for '{action}'."
        )
    try:
        if action == "start":
            _check_fps(fps)
            if device is None:
                device = sounddevice.query_devices(kind="output")["index"]
            if LTC_PROCESS is not None:
                log.info("Timecode already running")
            else:
                ltc_config = {
                    "sample_rate": sample_rate,
                    "fps": fps,
                    "device": device,
                    "use_system_time": not no_system_time,
                }
                stop_event = Event()
                ltc_process_temp = Process(
                    target=_run_generator, args=(ltc_config, stop_event)
                )
                ltc_process_temp.start()
                LTC_PROCESS = (ltc_process_temp, stop_event)
                log.info(f"Started timecode generation on device {device} at {fps} fps")
                time.sleep(3)
        elif action == "jamsync":
            if duration is None or duration <= 0:
                log.error("jamsync requires a positive --duration in seconds!")
            else:
                ltc_config = {
                    "sample_rate": sample_rate,
                    "fps": fps,
                    "device": device,
                    "use_system_time": not no_system_time,
                }
                stop_event = Event()
                ltc_process_temp = Process(
                    target=_run_generator, args=(ltc_config, stop_event)
                )
                ltc_process_temp.start()
                log.info(
                    f"Started jamsync timecode generation on device {device} "
                    f"at {fps} fps for {duration} second(s)"
                )
                time.sleep(duration)
                stop_event.set()
                ltc_process_temp.join()
                log.info("Stopped jamsync timecode generation")
        elif action == "stop" and LTC_PROCESS is not None:
            log.info("Stopping timecode generation")
            LTC_PROCESS[1].set()
            LTC_PROCESS = None
        else:
            log.info("No valid options for timecode generator provided!")
    except (RuntimeError, sounddevice.PortAudioError) as e:
        log.error("Failed to execute timecode generator action", error=str(e))
    if KEEP_OPEN:
        _run_repl(click.get_current_context())


def _check_fps(fps: int) -> None:
    """
    Check that all connected cameras are configured to the given frame rate.

    Queries the state of every camera in ``CONNECTED_GOPROS`` and compares its
    frame rate setting with ``fps``. Mismatches are reported as warnings through
    the logger; nothing is raised or changed on the cameras.

    Parameters
    ----------
    fps : int
        Expected frame rate of the timecode, in frames per second.
    """
    log = logger.bind(command="generate_timecode")
    global CONNECTED_GOPROS
    settings_map = _load_bundled_json("OpenGoPro_Settings.json")
    invalid_cameras = []
    for connection in CONNECTED_GOPROS:
        request_path = "gopro/camera/state"
        response = make_gopro_request(connection, request_path)
        if response is not None and response.status_code == 200:
            camera_fps = int(
                (
                    settings_map["3"]["options"][str(response.json()["settings"]["3"])]
                ).split(".")[0]
            )
            if camera_fps != fps:
                invalid_cameras.append((connection._identifier, camera_fps))

    if len(invalid_cameras) > 0:
        log.warning("Invalid Fps settings found")
        log.warning(f"Timecode Setting: {fps}fps")
        for identifier, cam_fps in invalid_cameras:
            log.warning(f"Camera {identifier}: {cam_fps}fps")


@cli.command()
@click.option("--save_path", default=None, type=click.Path())
def fetchdata(save_path: str | None) -> None:  # numpydoc ignore=GL03
    """
    Fetch recorded media from all connected GoPro cameras.

    \f

    Parameters
    ----------
    save_path : str, optional
        Directory to save the fetched media to. If None, a default path is used.

    Raises
    ------
    RuntimeError
        If starting the fetch process fails.
    """
    log = logger.bind(command="fetch_data")
    try:
        fetch_process = Process(
            target=fetch_recorded,
            args=(CONNECTED_GOPROS, save_path),
            daemon=False,
        )
        fetch_process.start()
    except RuntimeError as e:
        log.error("Failed to start fetch process", error=str(e))
    if KEEP_OPEN:
        _run_repl(click.get_current_context())


@cli.command()
@click.argument("identifiers", default=None, type=str)
@click.argument("setting", type=str)
@click.argument("option", type=str)
def change_setting(  # numpydoc ignore=GL03
    identifiers: str | None, setting: str, option: str
) -> None:
    """
    Change a setting of all or subset of all connected GoPros.

    \f

    Parameters
    ----------
    identifiers : str or None
        Identifiers or names of the connected GoPros. If None,
        setting is changed for all connected GoPros.
    setting : str
        Setting ID or name to change.
    option : str
        Option ID or name to set the setting to.
    """
    global CONNECTED_GOPROS
    log = logger.bind(command="change_setting")
    try:
        if identifiers is None:
            identifiers_list = [con.identifier for con in CONNECTED_GOPROS]
        else:
            identifiers_list = [
                arg.strip() for arg in identifiers.split(",") if arg.strip()
            ]
        for identifier in identifiers_list:
            connection = next(
                (
                    con
                    for con in CONNECTED_GOPROS
                    if con.identifier == identifier
                    or (isinstance(con, WiredConnection) and con.name == identifier)
                ),
                None,
            )
            if connection is None:
                log.warning(f"{identifier} is not connected")
            else:
                sid, oid = parse_setting(setting, option)
                request_path = f"gopro/camera/setting?option={oid}&setting={sid}"
                response = make_gopro_request(connection, request_path)
                if response is not None and response.status_code == 200:
                    log.info(f"Changed {setting} for {identifier} to {option}")
                else:
                    log.warning(f"{setting} for {identifier} could not be changed")
    except RuntimeError as e:
        log.error("Failed to change setting", error=str(e))
    if KEEP_OPEN:
        _run_repl(click.get_current_context())


@cli.command()
@click.argument("action", type=click.Choice(["start", "stop"]), default=None)
def preview_stream(action: str) -> None:  # numpydoc ignore=GL03
    """
    Start or stop the preview stream of the connected GoPros.

    \f

    Parameters
    ----------
    action : {"start", "stop"}
        Whether to start a new preview stream or stop the running ones.
    """
    log = logger.bind(command="preview-stream")
    global CONNECTED_GOPROS
    global PREVIEW_PROCESS
    try:
        cams_available = CONNECTED_GOPROS is not None and len(CONNECTED_GOPROS) > 0
        if action == "start" and cams_available:
            if PREVIEW_PROCESS is not None:
                log.info("Preview Stream already running")
            else:
                stop_event = multiprocessing.Event()
                preview_process_temp = Process(
                    target=_run_preview,
                    args=(serializable_connections(CONNECTED_GOPROS), stop_event),
                )
                preview_process_temp.start()
                PREVIEW_PROCESS = (preview_process_temp, stop_event)
        elif action == "stop":
            if PREVIEW_PROCESS is None:
                log.info("No active Preview Stream running")
            else:
                PREVIEW_PROCESS[1].set()
                PREVIEW_PROCESS = None
        else:
            log.warning(
                "Preview could not be started: Invalid parameters/No GoPros available"
            )
    except RuntimeError as e:
        log.error("Failed to execute preview action", error=str(e))
    if KEEP_OPEN:
        _run_repl(click.get_current_context())


def _run_preview(
    serials: set[WiredConnection | WirelessConnection], stop_event: SyncEvent
) -> None:
    """
    Run the preview stream in the current process.

    Parameters
    ----------
    serials : set of WiredConnection or WirelessConnection
        Connections to show the preview streams of.
    stop_event : multiprocessing.synchronize.Event
        Event that, when set, stops the preview.
    """
    log = logger.bind(command="preview-stream")
    _ = PreviewStream(serials, stop_event, log)


@cli.command()
@click.argument("camera_ref", type=str, required=False)
@click.option("--export", "export_path", help="Export settings to a path.")
@click.option("--import", "import_path", help="Import settings from a path.")
def settings(
    camera_ref: str | None, export_path: str | None, import_path: str | None
) -> None:  # numpydoc ignore=GL03
    """
    Import or export settings for a specified connected GoPro camera.

    \f

    Parameters
    ----------
    camera_ref : str or None
        Identifier or name of the connected GoPro camera. If None, a warning is issued.
    export_path : str or None
        Path to export the camera settings to. If None, no export is performed.
    import_path : str or None
        Path to import camera settings from. If None, no import is performed.
    """
    log = logger.bind(command="settings")

    if not camera_ref:
        log.warning("No identifier provided. Usage: settings <camera_ref>")
        return

    global CONNECTED_GOPROS
    connection = next(
        (
            con
            for con in CONNECTED_GOPROS
            if con._identifier == camera_ref or con._name == camera_ref
        ),
        None,
    )
    if connection is None:
        log.warning(f"{camera_ref} is not connected")
        return
    if export_path:
        request_path = "gopro/camera/state"
        response = make_gopro_request(connection, request_path)
        if response is not None and response.status_code == 200:
            response_data = response.json()["settings"]

            # settingID list
            settings_map = _load_bundled_json("OpenGoPro_Settings.json")

            response_data = {
                k: v for k, v in response_data.items() if k in settings_map
            }
            with Path(export_path).open("w") as f:
                json.dump(response_data, f, indent=4)
            log.info(f"Exported settings for {camera_ref} to {export_path}")
        else:
            log.warning(f"Settings export for {camera_ref} failed")
    elif import_path:
        with Path(import_path).open("r") as f:
            settings_data = json.load(f)
        for setting, value in settings_data.items():
            sid, oid = parse_setting(str(setting), str(value), mode="camera_ref")
            if sid is None or oid is None:
                log.warning(f"Could not parse setting {setting} with value {value}")
                continue
            request_path = f"gopro/camera/setting?option={oid}&setting={sid}"
            response = make_gopro_request(connection, request_path)
            setting_name, option_name = parse_setting(
                str(setting), str(value), mode="name"
            )
            if response is not None and response.status_code == 200:
                log.info(f"Changed {setting_name} for {camera_ref} to {option_name}")
            else:
                log.warning(
                    f"{setting_name} for {camera_ref} "
                    f"could not be changed to {option_name}"
                )
    else:
        log.warning("No action specified. Use --export or --import.")


@cli.command()
@click.option("--settings", is_flag=True, show_default=False)
@click.option("--status", is_flag=True, show_default=False)
@click.argument("identifiers", default=None, type=str)
def get_camera_state(  # numpydoc ignore=GL03
    identifiers: str | None, settings: bool, status: bool
) -> None:
    """
    Show the settings and/or statuses of connected GoPros.

    \f

    Parameters
    ----------
    identifiers : str or None
        Comma-separated identifiers or names of the GoPros to query. If None,
        all connected GoPros are queried.
    settings : bool
        Whether to include the camera settings in the output.
    status : bool
        Whether to include the camera statuses in the output.
    """
    global CONNECTED_GOPROS
    log = logger.bind(command="get_camera_state")
    if identifiers is None:
        identifiers_list = [con.identifier for con in CONNECTED_GOPROS]
    else:
        identifiers_list = [
            arg.strip() for arg in identifiers.split(",") if arg.strip()
        ]
    table_settings: dict[str, Any] = {}
    table_statuses: dict[str, Any] = {}
    identifiers_type = []
    try:
        for identifier in identifiers_list:
            connection = next(
                (
                    con
                    for con in CONNECTED_GOPROS
                    if con.identifier == identifier
                    or (isinstance(con, WiredConnection) and con.name == identifier)
                ),
                None,
            )
            if connection is None:
                log.warning(f"{identifier} is not connected")
            else:
                con_type = "Undefined"
                if isinstance(connection, WirelessConnection):
                    con_type = "Wireless"
                elif isinstance(connection, WiredConnection):
                    con_type = "USB"
                identifiers_type.append(f"{identifier} ({con_type})")
                request_path = "gopro/camera/state"
                response = make_gopro_request(connection, request_path)
                if response is not None and response.status_code == 200:
                    response_data = response.json()
                    for key, value in response_data["settings"].items():
                        name, option = parse_setting(key, str(value), mode="name")
                        if name is None:
                            continue
                        if name in table_settings:
                            table_settings[name].append(option)
                        else:
                            table_settings[name] = [name, option]
                    for key, value in response_data["status"].items():
                        name = parse_status(key)
                        if name in table_statuses:
                            table_statuses[name].append(value)
                        else:
                            table_statuses[name] = [name, value]
                else:
                    log.warning(f"State request for {identifier} failed")

        if not (status and not settings):
            log.info("\n####\nCamera settings:\n####")
            headers = ["Settings"]
            headers.extend(identifiers_type)
            table_data = [table_settings[key] for key in table_settings]
            print(tabulate(table_data, headers=headers, tablefmt="fancy_grid"))
        if not (settings and not status):
            log.info("\n####\nCamera statuses:\n####")
            headers = ["Status"]
            headers.extend(identifiers_type)
            table_data = [table_statuses[key] for key in table_statuses]
            print(tabulate(table_data, headers=headers, tablefmt="fancy_grid"))
    except RuntimeError as e:
        log.error("Failed to get camera state", error=str(e))
    if KEEP_OPEN:
        _run_repl(click.get_current_context())


@cli.command()
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
def completion(shell: str) -> None:  # numpydoc ignore=GL03
    """
    Print the shell completion script for SHELL.

    Enable completion for the current shell session with
    ``eval "$(pytermite completion bash)"`` (use ``zsh`` or ``fish`` accordingly).

    \f

    Parameters
    ----------
    shell : {"bash", "zsh", "fish"}
        The shell to generate the completion script for.
    """
    comp_cls = get_completion_class(shell)
    if comp_cls is None:  # pragma: no cover - guarded by click.Choice
        raise click.BadParameter(f"Unsupported shell: {shell}")
    script = comp_cls(cli, {}, "pytermite", "_PYTERMITE_COMPLETE").source()
    click.echo(script, nl=False)


def _run_generator(config: dict, stop_event: SyncEvent) -> None:
    """
    Run the linear timecode generator in the current process.

    Parameters
    ----------
    config : dict
        Generator configuration.
    stop_event : multiprocessing.synchronize.Event
        Event that, when set, stops the generator.
    """
    generator = LTCGenerator(config, stop_event)
    generator.run()


def _exit_handler() -> None:
    """
    Atexit handler to close connections on process exit.
    """  # ruff: ignore[D200]
    log = logger.bind()
    log.debug("Exiting pyTermite CLI")
    log.info("Closing all connections")
    global CONNECTED_GOPROS
    global LTC_PROCESS
    global PREVIEW_PROCESS
    if PREVIEW_PROCESS is not None:
        PREVIEW_PROCESS[1].set()
        PREVIEW_PROCESS = None
    if LTC_PROCESS is not None:
        LTC_PROCESS[1].set()
        LTC_PROCESS = None
    asyncio.run(close_gopros(gopros=CONNECTED_GOPROS))


atexit.register(_exit_handler)
