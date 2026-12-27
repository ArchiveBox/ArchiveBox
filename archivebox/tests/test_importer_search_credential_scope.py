"""Shared importer API keys stay live rather than being pinned to new crawls."""

import pytest
from abx_dl.models import PluginEnv

from archivebox.config.common import build_crawl_config_snapshot, get_config
from archivebox.machine.models import Machine
from archivebox.personas.models import Persona

pytestmark = pytest.mark.django_db


def test_search_keys_reach_plugin_without_copying_into_crawl_config():
    key = "KAGI_SEARCH_API_KEY"
    server_key = "dummy-machine-key"
    persona_key = "dummy-persona-key"
    # The shared default belongs on Machine. An environment override
    # would force the same value on every persona on this worker.
    machine = Machine.current()
    machine.config = {**(machine.config or {}), key: server_key}
    machine.save(update_fields=["config"])
    persona = Persona.objects.create(name="Separate credentials", config={key: persona_key})

    # Use the same live config -> child environment transformation as the worker.
    global_config = get_config()
    persona_config = get_config(persona=persona)
    assert PluginEnv(**global_config.model_dump(mode="json")).to_env()[key] == server_key
    assert PluginEnv(**persona_config.model_dump(mode="json")).to_env()[key] == persona_key
    assert key not in build_crawl_config_snapshot()
    assert key not in build_crawl_config_snapshot(persona=persona)
