# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operator email, an optional part of the core: the agent's notifications go through the
operator's own SMTP server. broker.py is the per-session broker (entry ../nsight-notify-broker),
config.py the operator's mail settings, smtp.py the sending; presets/ holds the known servers."""
