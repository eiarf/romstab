"""Test registry."""
from . import t_bench, t_conn, t_hardware, t_media, t_power, t_stress, t_system

REGISTRY = {}
for _m in (t_system, t_hardware, t_stress, t_media, t_conn, t_power, t_bench):
    REGISTRY.update(_m.TESTS)
