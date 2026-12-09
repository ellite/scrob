"""Refreshing a show extends its TVDB mapping and rebuilds the stored
positions of every order it uses, then merges TVDB-numbered rows (#598)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import episode_order


class _Nested:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _db(order_keys, has_mapping):
    keys = MagicMock()
    keys.scalars.return_value.all.return_value = order_keys
    mapping = MagicMock()
    mapping.first.return_value = (1,) if has_mapping else None
    db = AsyncMock()
    db.execute.side_effect = [keys, mapping]
    db.begin_nested = MagicMock(return_value=_Nested())
    return db


SHOW = SimpleNamespace(id=5, tmdb_id=283428, tvdb_id=459627)


@pytest.mark.asyncio
async def test_refresh_extends_mapping_rebuilds_positions_and_merges():
    db = _db(["tvdb:aired", "tvdb:absolute"], has_mapping=True)
    with patch.object(episode_order, "extend_episode_order_mapping", AsyncMock(return_value=[1, 2])) as extend, \
         patch.object(episode_order, "build_order_positions", AsyncMock(return_value={"positions": 28})) as build, \
         patch.object(episode_order, "reconcile_divergent_episode_media", AsyncMock()) as reconcile:
        summary = await episode_order.refresh_episode_orders_for_show(
            db, SHOW, "tmdb", "tvdb", force_mapping=True,
        )
    extend.assert_awaited_once()
    assert {c.args[2] for c in build.await_args_list} == {"tvdb:aired", "tvdb:absolute"}
    assert all(c.kwargs["rebuild_positions"] and not c.kwargs.get("force") for c in build.await_args_list)
    reconcile.assert_awaited_once_with(db, SHOW)
    assert summary == {"mapping": {"added": 2}, "orders": {"tvdb:aired": 28, "tvdb:absolute": 28}}


@pytest.mark.asyncio
async def test_show_without_tvdb_orders_is_left_alone():
    db = _db([], has_mapping=False)
    with patch.object(episode_order, "extend_episode_order_mapping", AsyncMock()) as extend, \
         patch.object(episode_order, "build_order_positions", AsyncMock()) as build, \
         patch.object(episode_order, "reconcile_divergent_episode_media", AsyncMock()) as reconcile:
        await episode_order.refresh_episode_orders_for_show(db, SHOW, "tmdb", "tvdb", force_mapping=True)
    extend.assert_not_awaited()
    build.assert_not_awaited()
    reconcile.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failing_order_does_not_stop_the_others():
    db = _db(["tvdb:aired", "tvdb:absolute"], has_mapping=True)
    build = AsyncMock(side_effect=[ValueError("no episodes"), {"positions": 3}])
    with patch.object(episode_order, "extend_episode_order_mapping", AsyncMock(return_value=[])), \
         patch.object(episode_order, "build_order_positions", build), \
         patch.object(episode_order, "reconcile_divergent_episode_media", AsyncMock()) as reconcile:
        summary = await episode_order.refresh_episode_orders_for_show(
            db, SHOW, "tmdb", "tvdb", force_mapping=False,
        )
    assert summary["orders"] == {"tvdb:absolute": 3}
    reconcile.assert_awaited_once()
