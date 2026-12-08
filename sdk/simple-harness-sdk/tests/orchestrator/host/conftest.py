# SPDX-License-Identifier: Apache-2.0
"""提供授权与恢复测试所需的宿主恢复租约。"""

import pytest
from recovery_fixture import install_recovery_identity


@pytest.fixture
def recovery_owner_identity(monkeypatch):
    install_recovery_identity(monkeypatch)
