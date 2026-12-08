# SPDX-FileCopyrightText: 2026 California Institute of Technology.
# SPDX-FileCopyrightText: 2020 CERN.
# SPDX-FileCopyrightText: 2022-2026 Graz University of Technology.
# SPDX-FileCopyrightText: 2026 Northwestern University.
# SPDX-FileCopyrightText: 2026 CESNET a.l.e.
# SPDX-License-Identifier: MIT

"""Invenio module to ease the creation and management of applications."""

import os
import signal
from distutils.dir_util import copy_tree
from os import environ
from pathlib import Path
from shutil import copyfile
from subprocess import PIPE
from subprocess import Popen as popen

import click

from ..helpers import env, filesystem
from ..helpers.package_managers import LocalOp
from ..helpers.process import ProcessResponse
from ..helpers.rpc import RPCOp
from .commands import Commands


class LocalCommands(Commands):
    """Local CLI commands."""

    def __init__(self, cli_config):
        """Constructor."""
        super().__init__(cli_config)

    def _symlink_assets_templates(self, files_to_link):
        """Symlink the assets folder."""
        assets = "assets"
        click.secho("Symlinking {}...".format(assets), fg="green")

        instance_path = self.cli_config.get_instance_path()
        project_dir = self.cli_config.get_project_dir()
        for file_path in files_to_link:
            file_path = Path(file_path)
            relative_path = file_path.relative_to(instance_path)
            target_path = project_dir / relative_path
            filesystem.force_symlink(target_path, file_path)

    def _copy_statics_and_assets(self):
        """Copy project's statics and assets into instance dir."""
        click.secho("Copying project statics and assets...", fg="green")

        # static and assets folders do not exist in non-RDM contexts
        rdm_static_dir_exists = os.path.exists("static")
        rdm_assets_dir_exists = os.path.exists("assets")

        if rdm_static_dir_exists:
            static = "static"
            src_dir = self.cli_config.get_project_dir() / static
            src_dir = str(src_dir)  # copy_tree below doesn't accept Path objects
            dst_dir = self.cli_config.get_instance_path() / static
            dst_dir = str(dst_dir)
            # using it for a different purpose then intended but very useful
            copy_tree(src_dir, dst_dir)

        if rdm_assets_dir_exists:
            assets = "assets"
            src_dir = self.cli_config.get_project_dir() / assets
            src_dir = str(src_dir)
            dst_dir = self.cli_config.get_instance_path() / assets
            dst_dir = str(dst_dir)
            # The full path to the files that were copied is returned
            return copy_tree(src_dir, dst_dir)
        return []

    def _statics(self):
        # Symlink the instance's statics and assets
        copied_files = self._copy_statics_and_assets()
        self._symlink_assets_templates(copied_files)
        return ProcessResponse(
            output="Assets and statics updated.",
            status_code=0,
        )

    def _copy_js_lock_files(self):
        """Copy js lock files."""
        instance_path = self.cli_config.get_instance_path()
        project_dir = self.cli_config.get_project_dir()

        lock_file = self.cli_config.javascript_package_manager.lock_file_name
        source_path = project_dir / lock_file
        target_path = instance_path / "assets" / lock_file
        if Path(source_path).exists():
            copyfile(source_path, target_path)

        source_path = project_dir / "package.json"
        target_path = instance_path / "assets" / "package.json"
        if Path(source_path).exists():
            copyfile(source_path, target_path)

        return ProcessResponse(
            output="Copied js lock files to instance.", status_code=0
        )

    def update_statics_and_assets(self, force, debug=False, log_file=None):
        """High-level command to update less/js/images/... files.

        Needed here (parent) because is used by Assets and Install commands.
        """
        # Commands
        py_pkg_man = self.cli_config.python_package_manager
        js_pkg_man = self.cli_config.javascript_package_manager
        ops = [py_pkg_man.invenio_command("invenio", "collect", "--verbose")]

        if force:
            ops.append(
                py_pkg_man.invenio_command("invenio", "webpack", "clean", "create")
            )
            # We need to copy the js lock files here, since webpack regenerates
            # package.json and we want the locked version instead.
            ops.append(self._copy_js_lock_files)
            ops.append(py_pkg_man.invenio_command("invenio", "webpack", "install"))
        else:
            ops.append(py_pkg_man.invenio_command("invenio", "webpack", "create"))
            ops.append(self._copy_js_lock_files)
        ops.append(self._statics)
        ops.append(py_pkg_man.invenio_command("invenio", "webpack", "build"))
        # Keep the same messages for some of the operations for backward compatibility
        messages = {
            "build": "Building assets...",
            "install": "Installing JS dependencies...",
        }

        with env(FLASK_DEBUG="1" if debug else "0"):
            for op in ops:
                if isinstance(op, (LocalOp, RPCOp)):
                    if op.label in messages:
                        click.secho(messages[op.label], fg="green")
                    response = op(
                        env={"PIPENV_VERBOSITY": "-1", **js_pkg_man.env_overrides()},
                        log_file=log_file,
                    )
                else:
                    response = op()
                if response.status_code != 0:
                    break
        return response

    def _start_subprocess(self, command, env=None):
        return popen(command, env=env, start_new_session=True, stdout=PIPE, stderr=PIPE)

    def run_web(self, host, port, debug=True):
        """Run development server."""
        click.secho("Starting up local (development) server...", fg="green")
        run_env = environ.copy()
        run_env["FLASK_DEBUG"] = "1" if debug else "0"
        pkg_man = self.cli_config.python_package_manager
        proc = self._start_subprocess(
            pkg_man.run_command(
                "invenio",
                "run",
                "--cert",
                "docker/nginx/test.crt",
                "--key",
                "docker/nginx/test.key",
                "--host",
                host,
                "--port",
                port,
                "--extra-files",
                "invenio.cfg",
            ),
            env=run_env,
        )
        click.secho(f"Instance started!\nVisit https://{host}:{port}", fg="green")
        return [("Web server", proc)]

    def run_worker(
        self,
        celery_log_file=None,
        celery_log_level="INFO",
        celery_pool="prefork",
        jobs_scheduler=None,
        celery_schedulers=True,
    ):
        """Run Celery worker."""
        click.secho("Starting celery worker...", fg="green")

        pkg_man = self.cli_config.python_package_manager
        celery_command = pkg_man.run_command(
            "celery",
            "--app",
            "invenio_app.celery",
            "worker",
            "--events",
            "--loglevel",
            celery_log_level,
            "--pool",
            celery_pool,
            "--queues",
            "celery,low",
        )

        if celery_log_file:
            celery_command += [
                "--logfile",
                celery_log_file,
            ]

        processes = []
        proc = self._start_subprocess(celery_command)
        click.secho("Worker started!", fg="green")
        processes.append(("Celery worker", proc))

        if celery_schedulers:
            if jobs_scheduler != False:
                processes.extend(
                    self.run_jobs_scheduler(celery_log_file, celery_log_level)
                )
            processes.extend(self.run_task_scheduler(celery_log_file, celery_log_level))

        return processes

    def run_task_scheduler(self, celery_log_file=None, celery_log_level="INFO"):
        """Run Celery beat scheduler."""
        click.secho("Starting task scheduler...", fg="green")

        pkg_man = self.cli_config.python_package_manager
        beat_command = pkg_man.run_command(
            "celery",
            "--app",
            "invenio_app.celery",
            "beat",
            "--loglevel",
            celery_log_level,
        )

        if celery_log_file:
            beat_command += [
                "--logfile",
                celery_log_file,
            ]

        proc = self._start_subprocess(beat_command)
        click.secho("Task scheduler started!", fg="green")
        return [("Task scheduler", proc)]

    def run_jobs_scheduler(self, celery_log_file=None, celery_log_level="INFO"):
        """Run Celery beat scheduler for Invenio Jobs."""
        click.secho("Starting jobs scheduler...", fg="green")

        pkg_man = self.cli_config.python_package_manager
        beat_command = pkg_man.run_command(
            "celery",
            "--app",
            "invenio_app.celery",
            "beat",
            "--scheduler",
            "invenio_jobs.services.scheduler:RunScheduler",
            "--loglevel",
            celery_log_level,
        )

        if celery_log_file:
            beat_command += [
                "--logfile",
                celery_log_file,
            ]

        proc = self._start_subprocess(beat_command)
        click.secho("Jobs scheduler started!", fg="green")
        return [("Jobs scheduler", proc)]

    def run_all(
        self,
        host,
        port,
        debug=True,
        services=True,
        celery_log_file=None,
        celery_log_level="INFO",
        celery_pool="prefork",
        jobs_scheduler=None,
        celery_schedulers=True,
    ):
        """Run all services."""
        processes = [
            *self.run_web(host, port, debug),
            *self.run_worker(
                celery_log_file=celery_log_file,
                celery_log_level=celery_log_level,
                celery_pool=celery_pool,
                jobs_scheduler=jobs_scheduler,
                celery_schedulers=celery_schedulers,
            ),
        ]

        return processes
