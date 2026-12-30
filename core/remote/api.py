# SPDX-License-Identifier: GPL-3.0-or-later
"""The bridge that the app starts: wLib's own, extended by the remote worker.

core.api.Api knows nothing of the worker and works without it. A method here
that has a name of wLib's extends it, says so with `@override` and calls
`super()` (tests/test_remote_api.py checks the marks).
"""

from core.api import Api
from core.api_mixins.remote_worker import RemoteWorkerMixin


class RemoteApi(RemoteWorkerMixin, Api):
    pass
