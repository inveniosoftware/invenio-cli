# SPDX-FileCopyrightText: 2019-2021 CERN.
# SPDX-FileCopyrightText: 2019 Northwestern University.
# SPDX-FileCopyrightText: 2022 Forschungszentrum Jülich GmbH.
# SPDX-FileCopyrightText: 2024-2025 Graz University of Technology.
# SPDX-FileCopyrightText: 2026 CESNET a.l.e.
# SPDX-License-Identifier: MIT

"""Invenio module to ease the creation and management of applications."""

import os
from pathlib import Path

import click

from ..commands import (
    Commands,
    ContainersCommands,
    LocalCommands,
    RequirementsCommands,
    ServicesCommands,
    UpgradeCommands,
)
from ..helpers.cli_config import CLIConfig
from ..helpers.cookiecutter_wrapper import CookiecutterWrapper
from ..helpers.processes_supervisor import ProcessesSupervisor
from .assets import assets
from .containers import containers
from .install import install
from .packages import packages
from .services import services
from .translations import translations
from .utils import (
    combine_decorators,
    handle_process_response,
    pass_cli_config,
    run_steps,
)


@click.group()
@click.version_option()
@click.pass_context
def invenio_cli(ctx):
    """Initialize CLI context."""


invenio_cli.add_command(assets)
invenio_cli.add_command(containers)
invenio_cli.add_command(install)
invenio_cli.add_command(packages)
invenio_cli.add_command(services)
invenio_cli.add_command(translations)


@invenio_cli.command("check-requirements")
@click.option(
    "--development",
    "-d",
    default=False,
    is_flag=True,
    help="Check requirements for a local development installation.",
)
def check_requirements(development):
    """Checks the system fulfills the requirements."""
    click.secho("Checking requirements...", fg="green")
    steps = RequirementsCommands.check(development)
    on_fail = "Requirements not met."
    on_success = "All requirements are fulfilled."

    run_steps(steps, on_fail, on_success)


@invenio_cli.command()
@pass_cli_config
def shell(cli_config):
    """Shell command."""
    Commands(cli_config).shell()


@invenio_cli.command()
@click.option(
    "--debug/--no-debug",
    "-d/",
    default=False,
    is_flag=True,
    help="Enable Flask development mode (default: disabled).",
)
@pass_cli_config
def pyshell(cli_config, debug):
    """Python shell command."""
    Commands(cli_config).pyshell(debug=debug)


@invenio_cli.command()
@click.argument(
    "flavour",
    type=click.Choice(["RDM", "ILS"], case_sensitive=False),
    default="RDM",
    required=False,
)
@click.option(
    "-t", "--template", required=False, help="Cookiecutter path or git url to template"
)
@click.option(
    "-c",
    "--checkout",
    required=False,
    help="Branch, tag or commit to checkout if --template is a git url",
)  # noqa
@click.option(
    "--user-input/--no-input",
    default=True,
    help="If input is disabled, uses the defaults (if --config is also passed, uses values from an .invenio config file).",
    # noqa
)
@click.option(
    "--config", required=False, help="The .invenio configuration file to use."
)
def init(flavour, template, checkout, user_input, config):
    """Initializes the application according to the chosen flavour."""
    click.secho(
        "Initializing {flavour} application...".format(flavour=flavour), fg="green"
    )

    cookiecutter_kwargs = {
        "template": template,
        "checkout": checkout,
        "no_input": not user_input,
        "config": config,
    }
    cookiecutter_wrapper = CookiecutterWrapper(flavour, **cookiecutter_kwargs)

    try:
        click.secho("Running cookiecutter...", fg="green")
        project_dir = cookiecutter_wrapper.cookiecutter()

        click.secho("Writing invenio-cli config files...", fg="green")
        saved_replay = cookiecutter_wrapper.get_replay()
        CLIConfig.write(project_dir, flavour, saved_replay)

        click.secho("Creating logs directory...", fg="green")
        os.mkdir(Path(project_dir) / "logs")

    except Exception as e:
        click.secho(str(e), fg="red")

    finally:
        cookiecutter_wrapper.remove_config()


web_options = combine_decorators(
    click.option(
        "--host",
        "-h",
        default=None,
        help="The interface to bind to. The default is defined in the CLIConfig.",
    ),
    click.option(
        "--port",
        "-p",
        default=None,
        help="The port to bind to. The default is defined in the CLIConfig.",
    ),
    click.option(
        "--debug/--no-debug",
        "-d/",
        default=True,
        is_flag=True,
        help="Enable/disable debug mode including auto-reloading (default: enabled).",
    ),
)

services_option = click.option(
    "--services/--no-services",
    "-s/-n",
    default=True,
    is_flag=True,
    help="Enable/disable dockerized services (default: enabled).",
)

worker_options = combine_decorators(
    click.option(
        "--celery-log-file",
        default=None,
        help="Celery log file (default: None, this means logging to stderr)",
    ),
    click.option(
        "--celery-log-level",
        default="INFO",
        help="Celery log level (default: INFO)",
    ),
    click.option(
        "--celery-pool",
        type=click.Choice(
            ["prefork", "eventlet", "gevent", "solo", "processes", "threads", "custom"]
        ),
        default="prefork",
        help="Celery pool implementation (default: prefork, use solo for debugging)",
    ),
    click.option(
        "--celery-schedulers/--no-celery-schedulers",
        default=True,
        help="Enable/disable celery schedulers (for Invenio Jobs & celery tasks) (default: enabled)",
    ),
    click.option(
        "--jobs-scheduler/--no-jobs-scheduler",
        default=None,
        type=click.BOOL,
        help=(
            "Enable/disable the separate jobs scheduler. "
            "Deprecated: use --celery-schedulers instead. "
            "If omitted, --celery-schedulers determines the behavior."
        ),
    ),
)


@invenio_cli.group("run", invoke_without_command=True)
@web_options  # this and below for backwards-compatibility
@services_option
@worker_options
@pass_cli_config
@click.pass_context
def run_group(ctx, *args, **kwargs):
    """Run command group."""
    # For backward compatibility
    if ctx.invoked_subcommand is None:
        ctx.forward(run_all)


@run_group.command("web")
@services_option
@web_options
@pass_cli_config
def run_web(cli_config, host, port, debug, services):
    """Starts the local development web server."""
    if services:
        cmds = ServicesCommands(cli_config)
        response = cmds.ensure_containers_running()
        # fail and exit if containers are not running
        handle_process_response(response)

    host = host or cli_config.get_web_host()
    port = port or cli_config.get_web_port()

    commands = LocalCommands(cli_config)
    processes = commands.run_web(host=host, port=str(port), debug=debug)
    ProcessesSupervisor(click.echo).supervise(processes)


@run_group.command("worker")
@services_option
@worker_options
@pass_cli_config
def run_worker(
    cli_config,
    services,
    celery_log_file,
    celery_log_level,
    celery_pool,
    jobs_scheduler,
    celery_schedulers,
):
    """Starts the local development server."""
    if services:
        cmds = ServicesCommands(cli_config)
        response = cmds.ensure_containers_running()
        # fail and exit if containers are not running
        handle_process_response(response)

    if jobs_scheduler is not None:
        click.echo(
            "Warning: --jobs-scheduler is deprecated. "
            "Use --celery-schedulers instead.",
            err=True,
        )

    commands = LocalCommands(cli_config)
    processes = commands.run_worker(
        celery_log_file=celery_log_file,
        celery_log_level=celery_log_level,
        celery_pool=celery_pool,
        jobs_scheduler=jobs_scheduler,
        celery_schedulers=celery_schedulers,
    )
    ProcessesSupervisor(click.echo).supervise(processes)


@run_group.command("all")
@services_option
@web_options
@worker_options
@pass_cli_config
def run_all(
    cli_config,
    host,
    port,
    debug,
    services,
    celery_log_file,
    celery_log_level,
    celery_pool,
    jobs_scheduler,
    celery_schedulers,
):
    """Starts web and worker development servers."""
    if services:
        cmds = ServicesCommands(cli_config)
        response = cmds.ensure_containers_running()
        # fail and exit if containers are not running
        handle_process_response(response)

    if jobs_scheduler is not None:
        click.echo(
            "Warning: --jobs-scheduler is deprecated. "
            "Use --celery-schedulers instead.",
            err=True,
        )

    host = host or cli_config.get_web_host()
    port = port or cli_config.get_web_port()

    commands = LocalCommands(cli_config)
    processes = commands.run_all(
        host=host,
        port=str(port),
        debug=debug,
        services=services,
        celery_log_file=celery_log_file,
        celery_log_level=celery_log_level,
        celery_pool=celery_pool,
        jobs_scheduler=jobs_scheduler,
        celery_schedulers=celery_schedulers,
    )
    ProcessesSupervisor(click.echo).supervise(processes)


@invenio_cli.command()
@pass_cli_config
def destroy(cli_config):
    """Removes all associated resources (containers, images, volumes)."""
    commands = Commands(cli_config)
    services = ContainersCommands(cli_config)
    click.secho("Destroying containers, volumes, virtual environment...", fg="green")
    steps = commands.destroy()  # Destroy virtual environment
    steps.extend(services.destroy())  # Destroy services
    on_fail = (
        "Failed to destroy instance. You can destroy only services "
        + "using the services command: invenio-cli services destroy"
    )
    on_success = "Instance destroyed."

    run_steps(steps, on_fail, on_success)


@invenio_cli.command()
@click.option("--script", required=True, help="The path of custom migration script.")
@pass_cli_config
def upgrade(cli_config, script):
    """Upgrades the current instance to a newer version."""
    steps = UpgradeCommands(cli_config).upgrade(script)
    on_fail = "Upgrade failed."
    on_success = "Upgrade sucessfull."

    run_steps(steps, on_fail, on_success)
