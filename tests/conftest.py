# -*- coding: utf-8 -*-
"""测试期统一配置。

临板采样（FB_SAMPLE_ENABLED）会把每帧打分写进 reports/logs/fb_samples/ 作为
阈值回测用的真实样本；测试里的构造数据（300001 测试航天 等）绝不能混进去，
否则校准分布会被假数据带偏。故整个测试会话强制关闭采样，结束后恢复。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

import config


@pytest.fixture(autouse=True, scope="session")
def _disable_fb_sample():
    old = getattr(config, "FB_SAMPLE_ENABLED", True)
    config.FB_SAMPLE_ENABLED = False
    yield
    config.FB_SAMPLE_ENABLED = old
