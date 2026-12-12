# pyright: basic
import asyncio
import datetime
import io
import json
import logging
import os
import random
import re
import threading
import tempfile
from functools import wraps
from pathlib import Path
from typing import Optional

import dataframe_image as dfi
import discord
import pandas as pd
from discord.ext import commands, tasks
from selenium import webdriver

from modules import ChatHandler, WheelSpinner
from modules.league_config import LeagueConfig
from modules.preset_source import PresetNotFound, PresetSource
from modules.scheduler.scheduler import ScheduledEvent, Scheduler
from modules.sheets_client import SheetsClient, SheetsError


async def get_presets(a):
    return await asyncio.to_thread(PresetSource.default().names)


async def get_preset_tabs(ctx):
    preset_name = ctx.options.get("preset_name", "")
    if not preset_name:
        return []
    return await asyncio.to_thread(PresetSource.default().tabs, preset_name)


#: Scheduler function_names for the spin kinds wheelCog registers handlers
#: for; schedule-list and cancel filter on this set.
_SPIN_FUNCTIONS = ("spin_preset", "spin_custom", "spin_attendees")


def _attendee_race_label(data):
    """Human label for an attendee spin's payload: which race it targets."""
    season = data.get("season")
    round_number = data.get("round")
    if season is not None and round_number is not None:
        return f"S{season}R{round_number}"
    if season is not None:
        return f"S{season} most recent round"
    return "most recent marked race"


def _scheduled_spin_label(function_name, data):
    """The quote-label for a scheduled spin, in confirmations and cancels."""
    if function_name == "spin_attendees":
        return f"attendees ({_attendee_race_label(data)})"
    if function_name == "spin_custom" or data.get("custom_options"):
        return f"custom ({_short_label(data.get('custom_options'))})"
    return _short_label(data.get("preset_name") or "Unknown preset")


class WheelUserError(RuntimeError):
    """A failure whose message is safe and useful to put in the bot
    reply: sheet/tab/filter misconfiguration the caller can act on."""


class NoTabError(WheelUserError):
    """The requested spreadsheet tab does not exist."""


def _quit_driver(driver):
    """Quit a webdriver, swallowing and logging failures. Runs on the quit
    thread, so nothing may let an exception escape here."""
    try:
        driver.quit()
    except Exception:
        logging.exception("Failed to quit webdriver cleanly")



def wheel_command(needs_driver=True, is_interaction=True):
    """
    Decorator for wheel commands that handles common operations:
    - Defer the response
    - Set up and tear down webdriver (if needed)
    - Handle file attachments and responses

    The decorated function will be wrapped to handle common setup/teardown tasks.
    Original command functions don't need to call defer() or create/quit webdriver.

    Args:
        needs_driver: Whether the command needs a webdriver instance (default: True)
    """

    def decorator(func):
        @wraps(func)
        async def wrapper(self, ctx, *args, **kwargs):
            # First defer the interaction
            if is_interaction:
                await ctx.defer()
                bot_response = await ctx.respond(await ChatHandler.working_on_it())
            else:
                bot_response = await ctx.send(await ChatHandler.working_on_it())

            driver = None
            try:
                # Create the driver off the event loop — Firefox startup is blocking
                # and would freeze the bot from responding to other requests otherwise
                if needs_driver:
                    driver = await asyncio.to_thread(
                        webdriver.Firefox, options=self.driver_options
                    )

                try:
                    # Call the original function with or without driver
                    if needs_driver:
                        result = await func(
                            self,
                            ctx=ctx,
                            bot_response=bot_response,
                            driver=driver,
                            *args,
                            **kwargs,
                        )
                    else:
                        result = await func(
                            self, ctx=ctx, bot_response=bot_response, *args, **kwargs
                        )
                except WheelUserError as exc:
                    # Sheet/preset/filter misconfiguration: the message is
                    # ours and actionable by whoever owns the spreadsheet, so
                    # surface it in the reply (capped) without a traceback.
                    logging.warning(
                        f"Wheel command {func.__name__} rejected: {exc}"
                    )
                    result = (
                        # Filter/tab names are user text: escape mentions
                        # so a crafted '@everyone' can't ping, then cap.
                        f"That didn't work: "
                        f"{discord.utils.escape_mentions(str(exc))[:800]}\n"
                        "Check the preset/filter/spreadsheet settings.",
                        None,
                        None,
                        None,
                    )
                except Exception:
                    logging.error(
                        f"Error in wheel command {func.__name__}", exc_info=True
                    )
                    result = (
                        "Something went wrong running that wheel command - "
                        "check the bot logs.",
                        None,
                        None,
                        None,
                    )

                # Process the result if returned
                if result:
                    # Support both 3-tuple (old format) and 4-tuple (new format with role)
                    if len(result) == 4:
                        message, files, filename, role = result
                    else:
                        message, files, filename = result
                        role = None

                    if files is None:
                        await bot_response.edit(content=message)
                    else:
                        if isinstance(files, list):
                            response_attachment = [
                                discord.File(fp=f, filename=filename) for f in files
                            ]
                        else:
                            response_attachment = [
                                discord.File(fp=files, filename=filename)
                            ]
                        try:
                            # Build content with role mention if provided
                            if role:
                                content = f"{role.mention} {message}"
                            else:
                                content = f"{ctx.author.mention} {message}"
                        except Exception:
                            content = message
                        await bot_response.edit(
                            content=content,
                            files=response_attachment,
                        )
            finally:
                # Clean the driver down on a plain non-daemon thread. If this
                # command task was cancelled (bot shutdown, cancelled
                # interaction), an awaited quit is cancelled right back before
                # it runs and Firefox is left hanging; a bare thread runs the
                # quit to completion no matter what happens to this task.
                if driver:
                    threading.Thread(
                        target=_quit_driver, args=(driver,), name="webdriver-quit"
                    ).start()

        return wrapper

    return decorator


#: Attendance/penalty race columns are named S{season}R{round} (what
#: /mark_attendance writes attendance 0-marks into).
_ATT_RACE_COLUMN = re.compile(r"^S(\d+)R(\d+)$", re.IGNORECASE)

#: Preferred driver-name headers in the points sheet, checked case- and
#: space-insensitively before the looser "contains name/driver" scan.
_NAME_HEADER_CANDIDATES = (
    "name",
    "driver",
    "drivername",
    "fullname",
    "displayname",
    "iRacing Name".lower(),
    "desiredname",
)


def _attendance_columns(headers):
    """Race columns in the sheet headers as (season, round, header),
    ordered by (season, round)."""
    columns = []
    for header in headers:
        match = _ATT_RACE_COLUMN.match(str(header).strip())
        if match:
            # Keep the header verbatim: callers index into the raw grid with it.
            columns.append((int(match.group(1)), int(match.group(2)), header))
    columns.sort(key=lambda c: (c[0], c[1]))
    return columns


def _column_has_marks(headers, data_rows, race_column):
    """True when any row carries a non-blank mark in `race_column`."""
    idx = headers.index(race_column)
    return any(
        len(row) > idx and row[idx] is not None and str(row[idx]).strip()
        for row in data_rows
    )


def _resolve_attendee_column(headers, data_rows, season=None, round_number=None):
    """Pick the race column to spin attendees from.

    No options: the most recent race (max season, then round) that has any
    marks in the sheet. Season only: the most recent marked round of that
    season. Staff commonly pre-create future round columns — an empty
    column is not a race that has happened, so the defaults skip past them.
    Season and round: that exact column, marked or not. A round without a
    season is rejected — which season's round would otherwise be a guess.

    Raises WheelUserError with an actionable, sheet-quoted message.
    """
    columns = _attendance_columns(headers)
    if not columns:
        raise WheelUserError(
            f"The sheet has no S<season>R<round> race columns "
            f"(headers: {', '.join(str(h) for h in headers)[:600]})."
        )
    if round_number is not None and season is None:
        raise WheelUserError(
            "Pick a season too - I can't tell which season's "
            f"round {round_number} you mean."
        )
    if season is not None:
        in_season = [c for c in columns if c[0] == season]
        if not in_season:
            seasons = sorted({c[0] for c in columns})
            raise WheelUserError(
                f"No S{season}R... columns in the sheet. "
                f"Seasons available: {', '.join(str(s) for s in seasons)}."
            )
        if round_number is not None:
            exact = [c for c in in_season if c[1] == round_number]
            if not exact:
                rounds = ", ".join(str(c[1]) for c in in_season)
                raise WheelUserError(
                    f"Column S{season}R{round_number} is not in the sheet. "
                    f"Rounds available for season {season}: {rounds}."
                )
            return exact[0][2]
        candidates = in_season
        scope = f"S{season}"
    else:
        candidates = columns
        scope = "any S<season>R<round>"
    marked = [c for c in candidates if _column_has_marks(headers, data_rows, c[2])]
    if not marked:
        raise WheelUserError(
            f"No drivers are marked in any {scope} column of the sheet - "
            "has /mark_attendance been run?"
        )
    return max(marked, key=lambda c: (c[0], c[1]))[2]


def _attendee_name_column(headers):
    """Index of the driver-name column in the points sheet headers.

    Exact preferred candidates first (case/space-insensitive), then the
    first header containing 'name' or 'driver'. Raises WheelUserError
    listing the headers when nothing fits.
    """
    folded = [
        "".join(str(h).strip().lower().split()) for h in headers
    ]
    for candidate in _NAME_HEADER_CANDIDATES:
        key = "".join(candidate.lower().split())
        if key in folded:
            return folded.index(key)
    for idx, key in enumerate(folded):
        if ("name" in key or "driver" in key) and "id" not in key:
            return idx
    raise WheelUserError(
        "I couldn't find a driver name column in the points sheet. "
        f"Headers: {', '.join(str(h) for h in headers)[:600]}."
    )


def _race_attendees(headers, data_rows, race_column):
    """Driver names with a non-empty mark in `race_column`.

    A mark is anything written in the cell — /mark_attendance writes 0 for
    attendance, so a non-empty cell means the driver ran that race. Rows
    without a usable name are skipped.
    """
    col_idx = headers.index(race_column)
    name_idx = _attendee_name_column(headers)
    names = []
    for row in data_rows:
        if len(row) <= col_idx or row[col_idx] is None:
            continue
        if not str(row[col_idx]).strip():
            continue
        name = ""
        if len(row) > name_idx and row[name_idx] is not None:
            name = str(row[name_idx]).strip()
        if name:
            names.append(name)
    return names


def _short_label(value, limit=100):
    """Render a user-supplied string as a reply-safe label: truncated to
    `limit` chars and with mentions escaped so echoing it back can't
    exceed message limits or ping anyone."""
    text = str(value)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return discord.utils.escape_mentions(text)


class _WheelOption:
    def __init__(self, option: str, weight=1, on_select=None, include_text=None):
        self.option = option
        self.weight = weight
        self.on_select = on_select
        self.include_text = include_text if include_text is not None else ""


_CUSTOM_WEIGHT = re.compile(r"^(?P<text>.+)\s*=\s*(?P<weight>\d+)$")


#: Upper bound on a single option's weight. WheelSpinner materializes
#: one slice per unit of weight, so an unbounded `a=9999999999` would
#: allocate ~10 GB of list entries and hang the bot.
MAX_CUSTOM_WEIGHT = 100


def parse_custom_options(options_string):
    """Parse a comma-separated custom-option string into _WheelOptions.

    An option ending in ``=N`` where N is an integer in 1..MAX_CUSTOM_WEIGHT
    carries weight N; the suffix is stripped from the displayed text
    (``sorry I'm late=5`` -> "sorry I'm late" x5). Everything else is
    literal weight-1 text, so ``a=``, ``a=0``, ``a==2``, and overspiced
    ``a=101`` keep their ``=`` characters verbatim. Empty options are
    dropped.
    """
    options = []
    for raw in options_string.split(","):
        raw = raw.strip()
        if not raw:
            continue
        weight = 1
        match = _CUSTOM_WEIGHT.match(raw)
        if match:
            text = match.group("text").strip()
            parsed_weight = int(match.group("weight"))
            if 1 <= parsed_weight <= MAX_CUSTOM_WEIGHT and not text.endswith("="):
                weight = parsed_weight
                raw = text
        options.append(_WheelOption(raw, weight))
    return options



class WheelCog(commands.Cog):
    def __init__(
        self,
        bot,
        scheduler: Optional[Scheduler] = None,
        presets: Optional[PresetSource] = None,
        config: Optional[LeagueConfig] = None,
        sheets: Optional[SheetsClient] = None,
    ):
        # Days of week for schedule command
        self.days_of_week = {
            "monday": 0,
            "tuesday": 1,
            "wednesday": 2,
            "thursday": 3,
            "friday": 4,
            "saturday": 5,
            "sunday": 6,
        }

        self.presets = presets or PresetSource.default()
        self.presets.load()
        # Points/attendance sheet access for /spin attendees
        self.config = config or LeagueConfig.from_env()
        self.sheets = sheets or SheetsClient.from_env()
        options = webdriver.FirefoxOptions()
        options.add_argument("--headless")
        options.add_argument("--height=1100")
        options.add_argument("--width=1000")

        self.driver_options = options

        self.bot = bot
        self.scheduler = scheduler or Scheduler.from_env()
        self.scheduler.register_handler("spin_preset", self._run_scheduled_spin)
        self.scheduler.register_handler(
            "spin_custom", self._run_scheduled_custom_spin
        )
        self.scheduler.register_handler(
            "spin_attendees", self._run_scheduled_attendees_spin
        )
        self.check_scheduled_events.start()
        self.refresh_presets.start()

    spin = discord.SlashCommandGroup("spin", "Spin commands")
    schedule = discord.SlashCommandGroup("schedule", "Schedule commands")

    @tasks.loop(minutes=5)
    async def refresh_presets(self):
        """Refresh the presets frame every 5 minutes; old frame survives failures."""
        await self.presets.refresh()

    @tasks.loop(minutes=1)
    async def check_scheduled_events(self):
        """Execute every due scheduled event via the scheduler."""
        await self.scheduler.run_due()

    def _scheduled_role(self, channel, data):
        """The role to tag when a scheduled spin fires, or None."""
        role_id = data.get("role_id")
        if not role_id:
            return None
        try:
            return channel.guild.get_role(role_id)
        except Exception as e:
            logging.error(f"Error fetching role {role_id}: {str(e)}")
            return None

    async def _run_scheduled_spin(self, event: ScheduledEvent) -> None:
        """Handler for spin_preset events, dispatched by the scheduler."""
        channel = await self.bot.fetch_channel(int(event.channel_id))
        if not channel:
            logging.error(
                f"Channel {event.channel_id} not found for event {event.id}"
            )
            return

        data = json.loads(event.data) if event.data else {}
        await self.spin_preset_new_message(
            ctx=channel,
            preset_name=data.get("preset_name"),
            role=self._scheduled_role(channel, data),
        )

    async def _run_scheduled_custom_spin(self, event: ScheduledEvent) -> None:
        """Handler for spin_custom events, dispatched by the scheduler."""
        channel = await self.bot.fetch_channel(int(event.channel_id))
        if not channel:
            logging.error(
                f"Channel {event.channel_id} not found for event {event.id}"
            )
            return

        data = json.loads(event.data) if event.data else {}
        await self.spin_custom_new_message(
            ctx=channel,
            custom_options=data.get("custom_options"),
            role=self._scheduled_role(channel, data),
        )

    async def _run_scheduled_attendees_spin(self, event: ScheduledEvent) -> None:
        """Handler for spin_attendees events: resolves the race column from
        the sheet when the spin fires, not when it was scheduled."""
        channel = await self.bot.fetch_channel(int(event.channel_id))
        if not channel:
            logging.error(
                f"Channel {event.channel_id} not found for event {event.id}"
            )
            return

        data = json.loads(event.data) if event.data else {}
        await self.spin_attendees_new_message(
            ctx=channel,
            season=data.get("season"),
            round_number=data.get("round"),
            role=self._scheduled_role(channel, data),
        )

    @staticmethod
    def get_message(messages_file="messages.txt"):
        roll = random.random()
        path = Path(__file__).parent.parent / messages_file
        with open(path, "r", encoding="utf-8") as fp:
            messages = fp.readlines()
        lines = len(messages)
        return messages[int(int(roll * 100) % lines)].strip("\n")

    @spin.command(name="custom")
    @discord.option(
        "custom_options",
        str,
        required=True,
        description="Comma-separated options; 'text=N' gives that option weight N (e.g. sorry=3, not sorry=7)",
    )
    @discord.option(
        "role",
        discord.Role,
        required=False,
        description="Role to tag in the spin results",
    )
    async def wrap_custom(
        self, ctx, custom_options, role: Optional[discord.Role] = None
    ):
        """Spins a wheel with the provided custom options."""
        await self.spin_custom(ctx=ctx, custom_options=custom_options, role=role)

    @wheel_command()
    async def spin_custom(self, *args, **kwargs):
        """Context based wrapper to call generic_spin_custom"""
        return await self.generic_spin_custom(*args, **kwargs)

    @wheel_command(is_interaction=False)
    async def spin_custom_new_message(self, *args, **kwargs):
        """Non-interaction entry point used by the scheduler."""
        return await self.generic_spin_custom(*args, **kwargs)

    async def generic_spin_custom(
        self,
        ctx,
        custom_options: str,
        role: Optional[discord.Role] = None,
        driver=None,
        bot_response=None,
    ):
        opts_list = parse_custom_options(custom_options)
        if not opts_list:
            return (
                "Please provide comma-separated options to spin.",
                None,
                None,
                role,
            )
        wheel = WheelSpinner.WheelSpinner(opts_list)
        # return_gif does 90 blocking Selenium screenshots — run it off the event loop
        file = await asyncio.to_thread(wheel.return_gif, driver)
        return self.get_message(), file, "wheel.gif", role

    @spin.command(name="preset")
    @discord.option(
        "preset_name",
        str,
        required=True,
        autocomplete=discord.utils.basic_autocomplete(get_presets),
    )
    @discord.option(
        "role",
        discord.Role,
        required=False,
        description="Role to tag in the spin results",
    )
    async def wrap_preset(self, ctx, preset_name, role: Optional[discord.Role] = None):
        """Spins a preset wheel or colleciton of wheels based on the provided preset name"""
        await self.spin_preset(ctx=ctx, preset_name=preset_name, role=role)

    @wheel_command()
    async def spin_preset(self, *args, **kwargs):
        """Context based wrapper to call generic_spin_preset"""
        return await self.generic_spin_preset(*args, **kwargs)

    @wheel_command(is_interaction=False)
    async def spin_preset_new_message(self, *args, **kwargs):
        """Message based wrapper to call generic_spin_preset"""
        return await self.generic_spin_preset(*args, **kwargs)

    async def generic_spin_preset(
        self,
        ctx,
        preset_name,
        role: Optional[discord.Role] = None,
        driver=None,
        bot_response=None,
    ):
        try:
            await asyncio.to_thread(self.presets.load)
            preset = self.presets.preset(preset_name)
        except PresetNotFound:
            return f"I can't find a preset named {preset_name}.", None, None

        wheels = []
        for tab, raw_filter in preset.filters():
            filter_string = str(raw_filter).lower()
            try:
                opt_set = await self.generate_option_set(tab, filter_string)
            except Exception as e:
                logging.error(
                    f"Error processing tab {tab}, filter string {filter_string}: {str(e)}",
                    exc_info=True,
                )
                detail = (
                    discord.utils.escape_mentions(str(e))
                    if isinstance(e, WheelUserError)
                    else "something unexpected went wrong - details are in the bot logs."
                )
                return (
                    f"The preset {discord.utils.escape_mentions(str(preset_name))} "
                    f"ran into an error: {detail}",
                    None,
                    None,
                )

            wheel = WheelSpinner.WheelSpinner(opt_set)
            wheels.append(wheel)
            depth = 0
            next_spin = wheel.next_spin
            while next_spin is not None and depth < 10:
                next_tab, next_filter_string = next_spin
                next_opt_set = await self.generate_option_set(
                    next_tab, next_filter_string
                )
                next_wheel = WheelSpinner.WheelSpinner(next_opt_set)
                wheels.append(next_wheel)
                next_spin = next_wheel.next_spin
                depth += 1

        gifs = []
        responses = []
        for wheel in wheels:
            # return_gif does 90 blocking Selenium screenshots — run it off the event loop
            gifs.append(await asyncio.to_thread(wheel.return_gif, driver))
            responses.append(wheel.response)

        message = "{} {}".format(self.get_message(), " ".join(responses))
        return message, gifs, "wheel.gif", role

    @commands.slash_command(name="spinfo")
    @discord.option(
        "preset_name",
        str,
        required=True,
        autocomplete=discord.utils.basic_autocomplete(get_presets),
        description="The name of the preset to get info about",
    )
    @discord.option(
        "tab_name",
        str,
        required=True,
        description="The name of the tab to get info about (required if preset_name is provided)",
        autocomplete=discord.utils.basic_autocomplete(get_preset_tabs),
    )
    async def wrap_spinfo(self, ctx, preset_name, tab_name):
        """Get information about the weights for a particular tab (wheel) of a preset"""
        await self.spinfo(ctx=ctx, preset_name=preset_name, tab_name=tab_name)

    @wheel_command(needs_driver=False)
    async def spinfo(self, ctx, preset_name, tab_name, driver=None, bot_response=None):
        try:
            await asyncio.to_thread(self.presets.load)
            preset = self.presets.preset(preset_name)
            tab_name, filter_string = preset.resolve_tab(tab_name)
            filter_string = str(filter_string).lower()
        except PresetNotFound:
            return (
                f"I can't find tab {tab_name} on preset {preset_name}.",
                None,
                None,
            )
        try:
            opt_set = await self.generate_option_set(tab_name, filter_string)
        except Exception as e:
            logging.error(
                f"Error processing tab {tab_name}, filter string {filter_string}: {str(e)}",
                exc_info=True,
            )
            detail = (
                discord.utils.escape_mentions(str(e))
                if isinstance(e, WheelUserError)
                else "something unexpected went wrong - details are in the bot logs."
            )
            escaped_preset = discord.utils.escape_mentions(str(preset_name))
            return (
                f"The preset {escaped_preset} ran into an error: {detail}",
                None,
                None,
            )
        options_df = pd.DataFrame(
            [[option.option, option.weight, option.on_select] for option in opt_set],
            columns=["Option", "Weight", "OnSelect"],
        )
        # Get the percentage of each option
        total_weight = options_df["Weight"].sum()
        options_df["Percentage"] = options_df["Weight"] / total_weight
        # Get rid of extra columns
        outputdf = options_df[["Option", "Percentage"]]
        # Get rid of options with 0% chance
        outputdf = outputdf[outputdf["Percentage"] > 0]
        # Sort by percentage
        outputdf = outputdf.sort_values(by="Percentage", ascending=False)
        # Format the percentages
        outputdf["Percentage"] = [
            f"{round(100 * p, 2)}%" for p in outputdf["Percentage"]
        ]
        # Reset the index
        outputdf = outputdf.reset_index(drop=True)
        # Make the index 1-based
        outputdf.index = outputdf.index + 1
        # Render inside an OS temp dir so nothing lands in the CWD,
        # even if a later chunk fails mid-loop.
        rows = len(outputdf)
        images = []
        with tempfile.TemporaryDirectory() as tmpdir:
            run_id = f"{tmpdir}/table.png"
            # Export the dataframe to a series of images
            for i in range(0, rows, 30):
                await asyncio.to_thread(
                    dfi.export,
                    outputdf[i : i + 30],
                    run_id,
                    max_rows=-1,
                    dpi=100,
                    fontsize=20,
                    table_conversion="matplotlib",
                )
                fh = io.BytesIO()
                with open(run_id, "rb") as rendered:
                    fh.write(rendered.read())
                fh.seek(0)
                os.remove(run_id)
                images.append(fh)
        return (
            f"Here are the options for the preset {preset_name}, tab {tab_name}:",
            images,
            "options.png",
        )

    async def generate_option_set(self, tab, filter_string=""):
        try:
            df = await self.presets.read_tab(tab)
            if list(df.columns.values) == ["FALSE"]:
                raise NoTabError(f"Tab {tab} not found")
            pass
        except NoTabError as e:
            raise e
        except Exception as e:
            logging.error(f"Error processing tab {tab}: {str(e)}", exc_info=True)
            # str(e) from arbitrary sheet-client failures can carry request
            # and client internals; only the user-supplied tab name is safe
            # to show, so the reply gets a fixed message, logs get the rest.
            raise WheelUserError(
                f"I couldn't read the sheet tab '{tab}'. Check that the "
                "spreadsheet, tab name, and the bot's access are correct - "
                "details are in the bot logs."
            ) from e
        df.columns = df.columns.str.lower()
        filter_string = filter_string.strip(" ").lower()
        filters = filter_string.split(",")
        filter_queries = []
        weighting = None
        on_select = None
        response_text = None
        for filter in filters:
            try:
                if filter.find("|") > 0:
                    or_query = []
                    for option in filter.split("|"):
                        if option.find("<>") > 0:
                            a = option.split("<>")
                            or_query.append(
                                f"not `{a[0].strip(' ')}`.astype('string').str.lower().str.contains('{a[1].strip(' ')}')"
                            )
                        elif option.find(">=") > 0:
                            a = option.split(">=")
                            or_query.append(f"`{a[0].strip(' ')}`>={a[1].strip(' ')}")
                        elif option.find("<=") > 0:
                            a = option.split("<=")
                            or_query.append(f"`{a[0].strip(' ')}`<={a[1].strip(' ')}")
                        elif option.find("<") > 0:
                            a = option.split("<")
                            or_query.append(f"`{a[0].strip(' ')}`<{a[1].strip(' ')}")
                        elif option.find(">") > 0:
                            a = option.split(">")
                            or_query.append(f"`{a[0].strip(' ')}`>{a[1].strip(' ')}")
                        elif option.find(":") > 0:
                            a = option.split(":")
                            or_query.append(
                                f"`{a[0].strip(' ')}`.astype('string').str.lower().str.contains('{a[1].strip(' ')}')"
                            )
                        elif option.find("=") > 0:
                            a = option.split("=")
                            or_query.append(
                                f"`{a[0].strip(' ')}`.astype('string').str.lower()=='{a[1].strip(' ')}'"
                            )
                    filter_queries.append(" | ".join(or_query))
                else:
                    if filter.find("!weight=") >= 0:
                        weighting = filter.split("=")[1]
                    elif filter.find("!onselect=") >= 0:
                        on_select = filter.split("=")[1]
                    elif filter.find("!response=") >= 0:
                        response_text = filter.split("=")[1]
                    elif filter.find("<>") > 0:
                        a = filter.split("<>")
                        filter_queries.append(
                            f"not `{a[0].strip(' ')}`.astype('string').str.lower().str.contains('{a[1].strip(' ')}')"
                        )
                    elif filter.find(">=") > 0:
                        a = filter.split(">=")
                        filter_queries.append(f"`{a[0].strip(' ')}`>={a[1].strip(' ')}")
                    elif filter.find("<=") > 0:
                        a = filter.split("<=")
                        filter_queries.append(f"`{a[0].strip(' ')}`<={a[1].strip(' ')}")
                    elif filter.find("<") > 0:
                        a = filter.split("<")
                        filter_queries.append(f"`{a[0].strip(' ')}`<{a[1].strip(' ')}")
                    elif filter.find(">") > 0:
                        a = filter.split(">")
                        filter_queries.append(f"`{a[0].strip(' ')}`>{a[1].strip(' ')}")
                    elif filter.find(":") > 0:
                        a = filter.split(":")
                        filter_queries.append(
                            f"`{a[0].strip(' ')}`.astype('string').str.lower().str.contains('{a[1].strip(' ')}')"
                        )
                    elif filter.find("=") > 0:
                        a = filter.split("=")
                        filter_queries.append(
                            f"`{str(a[0].strip(' '))}`.astype('string').str.lower()=='{a[1].strip(' ')}'"
                        )
            except Exception as e:
                logging.error(f"Error processing filter {filter}: {str(e)}")
                raise WheelUserError("One of your filters is not properly formatted") from e

        filtereddf = df
        for query_string in filter_queries:
            try:
                filtereddf = filtereddf.query(query_string)
            except Exception as e:
                logging.error(f"Error processing filter {query_string}: {str(e)}")
                raise WheelUserError("Something is wrong with one of your filters.") from e
        if filtereddf.empty:
            raise WheelUserError(f"Your filter {filter} returned no results")
        selections = filtereddf.to_dict("records")
        if weighting is None:
            for selection in selections:
                selection["nullweight"] = 1
                weighting = "nullweight"
        if on_select is None:
            for selection in selections:
                selection["nullonSelect"] = None
                on_select = "nullonSelect"

        option_set = [
            _WheelOption(
                selection["fullname"],
                int(selection[weighting]),
                selection[on_select],
                None if response_text is None else selection[response_text],
            )
            for selection in selections
        ]
        return option_set

    @spin.command(name="order")
    @discord.option(
        "custom_options",
        str,
        required=False,
        default=None,
        description="Comma-separated custom options",
    )
    async def wrap_intermix(self, ctx, custom_options):
        """Returns a random ordering of the provided options."""
        await self.spintermix(ctx=ctx, custom_options=custom_options)

    @wheel_command()
    async def spintermix(
        self, ctx, custom_options: Optional[str] = None, driver=None, bot_response=None
    ):
        if custom_options:
            opts_list = [opt.strip() for opt in custom_options.split(",")]
            wheel = WheelSpinner.WheelSpinner.create_spindex(opts_list)
            file = await asyncio.to_thread(wheel.return_gif, driver)
            return self.get_message(), file, "wheel.gif"
        else:
            return "Please provide comma-separated options to mix.", None, None

    @spin.command(name="attendees")
    @discord.option(
        "season",
        int,
        required=False,
        default=None,
        description="Season number (default: the most recent season in the sheet)",
    )
    @discord.option(
        "round",
        int,
        required=False,
        default=None,
        description="Race round within that season (default: the most recent round)",
    )
    @discord.option(
        "role",
        discord.Role,
        required=False,
        description="Role to tag in the spin results",
    )
    async def wrap_attendees(
        self,
        ctx,
        season: Optional[int] = None,
        round: Optional[int] = None,
        role: Optional[discord.Role] = None,
    ):
        """Spin a wheel of every driver marked as having run a race.
        Defaults to the most recent race in the attendance sheet."""
        await self.spin_attendees(
            ctx=ctx, season=season, round_number=round, role=role
        )

    @wheel_command()
    async def spin_attendees(self, *args, **kwargs):
        """Context based wrapper to call generic_spin_attendees"""
        return await self.generic_spin_attendees(*args, **kwargs)

    @wheel_command(is_interaction=False)
    async def spin_attendees_new_message(self, *args, **kwargs):
        """Non-interaction entry point used by the scheduler."""
        return await self.generic_spin_attendees(*args, **kwargs)

    async def generic_spin_attendees(
        self,
        ctx,
        season: Optional[int] = None,
        round_number: Optional[int] = None,
        role: Optional[discord.Role] = None,
        driver=None,
        bot_response=None,
    ):
        """Build a wheel from the drivers marked in a race column of the
        points/attendance sheet — the same sheet/columns /mark_attendance
        writes (S{season}R{round}, 0 = ran). Read-only: nothing is written
        back. A driver counts as attending when their cell in the race
        column is non-empty."""
        sheet_id = os.getenv("ATTENDANCE_SHEET_ID")
        if not sheet_id:
            raise WheelUserError(
                "ATTENDANCE_SHEET_ID is not configured, so I can't read "
                "the attendance sheet."
            )
        try:
            headers, data_rows = await asyncio.to_thread(
                self.sheets.read_grid, sheet_id, self.config.points_sheet_name
            )
        except SheetsError as exc:
            raise WheelUserError(str(exc)) from exc

        column = _resolve_attendee_column(headers, data_rows, season, round_number)
        names = _race_attendees(headers, data_rows, column)
        if not names:
            raise WheelUserError(
                f"No drivers are marked as having run `{column}` - "
                "has /mark_attendance been run for that race?"
            )

        opts_list = [_WheelOption(name, 1) for name in names]
        wheel = WheelSpinner.WheelSpinner(opts_list)
        # return_gif does 90 blocking Selenium screenshots — run it off the event loop
        file = await asyncio.to_thread(wheel.return_gif, driver)
        return (
            f"Spinning the {len(names)} drivers marked in {column}! "
            + self.get_message(),
            file,
            "wheel.gif",
            role,
        )

    def _scheduled_time(self, day_of_week: str, hour: int, minute: int):
        """Next occurrence of day_of_week at hour:minute from now; if that
        instant has already passed today, roll forward to next week."""
        now = datetime.datetime.now()
        current_weekday = now.weekday()
        target_weekday = self.days_of_week[day_of_week.lower()]
        days_until = (target_weekday - current_weekday) % 7

        # If it's the same day and the time has already passed, schedule for next week
        if days_until == 0 and (
            now.hour > hour or (now.hour == hour and now.minute >= minute)
        ):
            days_until = 7

        target_date = now + datetime.timedelta(days=days_until)
        return datetime.datetime(
            year=target_date.year,
            month=target_date.month,
            day=target_date.day,
            hour=hour,
            minute=minute,
        )

    async def _schedule_spin_event(self, ctx, function_name, data, scheduled_time):
        """Shared tail of the schedule commands: postability check, persist,
        and confirmation. Returns the command result tuple."""
        timestamp = scheduled_time.timestamp()
        try:
            await self.bot.fetch_channel(ctx.channel.id)
        except Exception:
            await ctx.respond("I don't have permission to post in this channel.")
            return "I don't have permission to post in this channel.", None, None

        self.scheduler.schedule(
            timestamp=timestamp,
            function_name=function_name,
            message_id=ctx.interaction.id,
            channel_id=ctx.channel.id,
            data=data,
        )

        label = _scheduled_spin_label(function_name, json.loads(data))
        try:
            nick = ctx.author.nick if ctx.author.nick else ctx.author.name
        except Exception:
            nick = ctx.author.name

        await ctx.respond(
            f"{nick} scheduled spin of '{label}' for <t:{int(timestamp)}:R>. "
            "I'll post the results here when it's time!"
        )
        formatted_time = scheduled_time.strftime("%A, %B %d at %I:%M %p")
        return f"Scheduled spin of '{label}' for {formatted_time}", None, None

    @schedule.command(name="attendees")
    @discord.option(
        "day_of_week",
        description="The day of the week to schedule the spin",
        choices=[
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        ],
        required=True,
    )
    @discord.option(
        "hour",
        description="The hour to schedule the spin (0-23)",
        min_value=0,
        max_value=23,
        required=True,
    )
    @discord.option(
        "minute",
        description="The minute to schedule the spin (0-59)",
        min_value=0,
        max_value=59,
        required=True,
    )
    @discord.option(
        "season",
        int,
        required=False,
        default=None,
        description="Season number (default: most recent season with a marked race)",
    )
    @discord.option(
        "round",
        int,
        required=False,
        default=None,
        description="Race round within that season (default: most recent marked round)",
    )
    @discord.option(
        "role",
        discord.Role,
        required=False,
        description="Role to tag when the spin is executed",
    )
    async def schedule_attendees(
        self,
        ctx,
        day_of_week: str,
        hour: int,
        minute: int,
        season: Optional[int] = None,
        round: Optional[int] = None,
        role: Optional[discord.Role] = None,
    ):
        """Schedule a spin of a race's marked drivers. With no season/round,
        the spin resolves the most recent marked race when it fires."""
        await ctx.defer()

        if round is not None and season is None:
            await ctx.respond("Provide a season when you provide a round.")
            return "Validation failed for scheduled spin.", None, None

        data = json.dumps(
            {
                "season": season,
                "round": round,
                "role_id": role.id if role else None,
            }
        )
        return await self._schedule_spin_event(
            ctx, "spin_attendees", data, self._scheduled_time(day_of_week, hour, minute)
        )

    @schedule.command(name="spin")
    @discord.option(
        "day_of_week",
        description="The day of the week to schedule the spin",
        choices=[
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        ],
        required=True,
    )
    @discord.option(
        "hour",
        description="The hour to schedule the spin (0-23)",
        min_value=0,
        max_value=23,
        required=True,
    )
    @discord.option(
        "minute",
        description="The minute to schedule the spin (0-59)",
        min_value=0,
        max_value=59,
        required=True,
    )
    @discord.option(
        "preset_name",
        str,
        description="The preset to use for the spin (omit for a custom wheel)",
        autocomplete=get_presets,
        required=False,
    )
    @discord.option(
        "custom_options",
        str,
        description="Comma-separated custom options to schedule instead of a preset",
        required=False,
    )
    @discord.option(
        "role",
        discord.Role,
        required=False,
        description="Role to tag when the spin is executed",
    )
    async def schedule_spin(
        self,
        ctx,
        day_of_week: str,
        hour: int,
        minute: int,
        preset_name: Optional[str] = None,
        custom_options: Optional[str] = None,
        role: Optional[discord.Role] = None,
    ):
        """Schedule a preset or custom spin in the current channel for a specific day and time."""
        await ctx.defer()

        if bool(preset_name) == bool(custom_options):
            await ctx.respond(
                "Provide exactly one of preset_name or custom_options, not "
                "both (and not neither)."
            )
            return "Validation failed for scheduled spin.", None, None
        if custom_options is not None and not any(
            opt.strip() for opt in custom_options.split(",")
        ):
            await ctx.respond(
                "custom_options didn't contain any actual options to spin."
            )
            return "Validation failed for scheduled spin.", None, None

        # Store data needed for the spin
        data = json.dumps(
            {
                "preset_name": preset_name,
                "custom_options": custom_options,
                "role_id": role.id if role else None,
            }
        )
        return await self._schedule_spin_event(
            ctx,
            "spin_preset" if preset_name else "spin_custom",
            data,
            self._scheduled_time(day_of_week, hour, minute),
        )

    @schedule.command(name="list")
    async def list_scheduled_spins(self, ctx):
        """List all scheduled spins that haven't been executed yet."""
        await ctx.defer()

        # Get all scheduled events
        scheduled_events = self.scheduler.all_active()

        # Filter for spin events
        spin_events = [
            event for event in scheduled_events
            if event.function_name in _SPIN_FUNCTIONS
        ]

        if not spin_events:
            await ctx.respond("There are no scheduled spins.")
            return "No scheduled spins found.", None, None

        # Build the response
        response = "# Scheduled Spins\n\n"

        for event in spin_events:
            # Use the timestamp directly for Discord timestamp formatting
            data = json.loads(event.data) if event.data else {}
            role_id = data.get("role_id")

            role_text = ""
            if role_id:
                try:
                    guild = ctx.guild
                    role = guild.get_role(role_id)
                    if role:
                        role_text = f"\n**Tag Role:** {role.name}"
                except Exception:
                    pass

            if event.function_name == "spin_attendees":
                what = f"**Attendees:** {_attendee_race_label(data)}\n"
            elif event.function_name == "spin_custom" or data.get("custom_options"):
                what = f"**Custom Options:** {_short_label(data.get('custom_options'))}\n"
            else:
                what = f"**Preset:** {_short_label(data.get('preset_name') or 'Unknown preset')}\n"
            response += (
                f"**ID:** {event.id}\n"
                f"{what}"
                f"**Scheduled Time:** <t:{int(event.timestamp)}:F> (<t:{int(event.timestamp)}:R>){role_text}\n\n"
            )

        await ctx.respond(response)
        return "Listed scheduled spins.", None, None

    @schedule.command(name="cancel")
    @discord.default_permissions(administrator=True)
    @discord.option(
        "event_id",
        description="The ID of the scheduled spin to cancel",
        type=int,
        required=True,
    )
    async def cancel_scheduled_spin(self, ctx, event_id: int):
        """Cancel a scheduled spin."""
        await ctx.defer()

        # Get the specific event
        all_events = self.scheduler.all_active()
        event = next(
            (
                e
                for e in all_events
                if e.id == event_id and e.function_name in _SPIN_FUNCTIONS
            ),
            None,
        )

        if not event:
            await ctx.respond(f"No scheduled spin found with ID {event_id}.")
            return f"No scheduled spin with ID {event_id}.", None, None

        # Cancel the event
        if self.scheduler.cancel(event_id):
            # Get the event details for the response
            data = json.loads(event.data) if event.data else {}
            label = _scheduled_spin_label(event.function_name, data)

            await ctx.respond(
                f"Successfully canceled the scheduled spin of '{label}' that was set for <t:{int(event.timestamp)}:F>."
            )
            return f"Canceled scheduled spin with ID {event_id}.", None, None
        else:
            await ctx.respond(
                f"Failed to cancel the scheduled spin with ID {event_id}."
            )
            return f"Failed to cancel scheduled spin with ID {event_id}.", None, None
