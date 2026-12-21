# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal credential: the host's side.

The operator's Modal token (an id and a secret) is kept in ~/.nsight/credentials/modal/modal.json
(directory 0700, file 0600). Only the host's Modal broker reads it; the agent's container never
mounts it. The broker builds its client from this file alone: neither the process environment
nor ~/.modal.toml is consulted.

  load(nsight_home)                              the validated credential, or None when none is
                                              configured: {"token_id", "token_secret"}
  save_check(token_id, token_secret)          ModalConfigError unless the pair is usable
  save(nsight_home, token_id, token_secret)     write it
  check(token_id, token_secret)              ask Modal which workspace the pair belongs to, in
                                              this process (it runs where `modal` imports: the
                                              integration's own venv)
"""
import contextlib
import os
import re
import threading
from pathlib import Path
import nsight_credential

FILE = "modal.json"
FIX = "nsight configure modal"

_VALUE = re.compile(r"[A-Za-z0-9_.-]{8,200}")
_FIELDS = ("token_id", "token_secret")

class ModalConfigError(Exception):
    """A problem the operator can fix; the message says how. It never contains the secret."""


class ModalUnreachable(Exception):
    """Modal could not be asked: the package is missing here, or Modal did not answer."""


def _bad(where):
    return ModalConfigError("%s is not a usable Modal credential; run '%s'" % (where, FIX))


def _check(data, where):
    if not isinstance(data, dict) or set(data) != set(_FIELDS):
        raise _bad(where)
    for name in _FIELDS:
        if not (isinstance(data[name], str) and _VALUE.fullmatch(data[name])):
            raise _bad(where)
    return dict(data)


def load(nsight_home):
    """The credential in NSIGHT_HOME/credentials/modal/modal.json, or None when there is none."""
    data = nsight_credential.read(nsight_home, "modal", FILE, ModalConfigError, FIX)
    if data is None:
        return None
    return _check(data, str(Path(nsight_home) / "credentials" / "modal" / FILE))


def save_check(token_id, token_secret):
    """ModalConfigError unless the pair is usable."""
    for what, value in (("id", token_id), ("secret", token_secret)):
        if not (isinstance(value, str) and _VALUE.fullmatch(value)):
            raise ModalConfigError("the Modal token %s is not usable (no spaces, 8 to 200 "
                                   "characters); run '%s'" % (what, FIX))


def save(nsight_home, token_id, token_secret):
    """Write the credential (private), after checking it."""
    save_check(token_id, token_secret)
    nsight_credential.write(nsight_home, "modal", FILE, {"token_id": token_id, "token_secret": token_secret})


def _scrub(text, *secrets):
    for s in secrets:
        text = text.replace(s, "***")
    return text


@contextlib.contextmanager
def _without_modal_variables():
    """A MODAL_* variable of the caller's must not stand in for the pair being checked."""
    held = {k: os.environ.pop(k) for k in [k for k in os.environ if k.startswith("MODAL_")]}
    try:
        yield
    finally:
        os.environ.update(held)


# How long Modal is given to answer a check. A first call on a new connection has been seen to
# take over a minute; a check says "unreachable" after this and moves on.
CHECK_WAIT_S = 15


def check(token_id, token_secret, wait_s=None):
    """The name of the workspace Modal says the pair belongs to. ModalConfigError when Modal
    refuses the pair; ModalUnreachable when it cannot be asked (`modal` does not import in this
    interpreter, no answer within wait_s, CHECK_WAIT_S by default)."""
    from nsight_modal import sdk
    wait_s = CHECK_WAIT_S if wait_s is None else wait_s
    answer = {}

    def ask():
        try:
            answer["value"] = sdk.verify(token_id, token_secret)
        except BaseException as e:  # re-raised below, in the caller's thread
            answer["error"] = e

    asking = threading.Thread(target=ask, daemon=True)
    with _without_modal_variables():  # held until the answer or the deadline, in this thread
        asking.start()
        asking.join(wait_s)
    if asking.is_alive():
        raise ModalUnreachable("Modal could not be reached: no answer in %g s" % wait_s)
    error = answer.get("error")
    if error is None:
        return answer["value"]
    if not isinstance(error, sdk.ModalError):
        raise error
    said = _scrub(str(error), token_id, token_secret)
    if error.status in (401, 403):
        raise ModalConfigError("Modal refused the token (%s); run '%s'" % (said, FIX)) from None
    raise ModalUnreachable("Modal could not be reached: %s" % said) from None
