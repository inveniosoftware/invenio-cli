# SPDX-FileCopyrightText: 2019 CERN.
# SPDX-FileCopyrightText: 2019 Northwestern University.
# SPDX-FileCopyrightText: 2026 CESNET a.l.e.
# SPDX-License-Identifier: MIT

"""Invenio Filesystem helper functions."""

import errno
import hashlib
import shutil
from os import listdir, remove, symlink, unlink
from os.path import isdir, lexists
from pathlib import Path

from .process import ProcessResponse

# Defining buffer size to avoid using too much memory
BUF_SIZE = 65536  # 64 KB


def hash_file(path_to_file):
    """Hash file to check for consistency."""
    sha256 = hashlib.sha256()

    with open(path_to_file, "rb") as f:
        while True:
            data = f.read(BUF_SIZE)
            if not data:
                break
            sha256.update(data)

    return sha256.hexdigest()


def get_created_files(folder):
    """Return the generated tree of files (and their hash) and folders."""
    files = {}
    for name in listdir(folder):
        path = Path(folder)  # Current path

        # Add files and their hash
        if not isdir(path / name):
            files[name] = hash_file(path / name)
        # Add dirs and their files
        else:
            files[name] = get_created_files(path / name)

    return files


def force_symlink(target, link_name):
    """Forcefully create symlink at link_name pointing to target."""
    output = f"Symlinked {target} successfully."
    try:
        symlink(target, link_name)
    except OSError as e:
        if e.errno == errno.EEXIST:
            remove(link_name)
            symlink(target, link_name)
            output = f"{output} Deleted already existing link."

    return ProcessResponse(output=output, status_code=0)


def copy_tree(src_dir, dst_dir):
    """Recursively copy src_dir into dst_dir, merging into existing dirs.

    Unlike plain ``shutil.copytree``, existing destination files are removed
    before copying, so symlinks pointing back at the source (as created by
    ``LocalCommands._symlink_assets_templates``) are replaced instead of
    raising ``SameFileError``.

    :returns: list of paths of the copied files in dst_dir.
    """
    copied = []

    def _copy(src, dst):
        if lexists(dst):
            unlink(dst)  # do not follow a symlink back into the source
        shutil.copy2(src, dst)
        copied.append(dst)

    shutil.copytree(src_dir, dst_dir, copy_function=_copy, dirs_exist_ok=True)
    return copied
