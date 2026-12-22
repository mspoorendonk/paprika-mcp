"""
Unit tests for features implemented from client feedback:
- Immediate cache updates on create_recipe / update_recipe
- Safe & strict recipe resolution (no accidental fuzzy scheduling of wrong recipes)
- Entry IDs in get_plan output
- delete_planned_meal and move_planned_meal tools
- Automatic grocery aisle categorization (never uncategorized)
- update_grocery_item and update_grocery_items (bulk) tools
"""
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from src.paprika_client import (
    AmbiguousMatchError,
    InvalidArgumentError,
    PaprikaClient,
    RecipeNotFoundError,
)
import src.server as server


@pytest.fixture
def client():
    c = PaprikaClient("test@example.com", "pass")
    c.token = "fake-token"
    return c


# ---------------------------------------------------------------------------
# 1. Recipe cache invalidation & immediate update on create_recipe
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_recipe_populates_cache_immediately(client):
    async def fake_request(method, endpoint, **kwargs):
        if method == "POST" and endpoint.startswith("/sync/recipe/"):
            return {"result": True}
        raise AssertionError(f"Unexpected: {method} {endpoint}")

    with patch.object(client, "_make_authenticated_request", side_effect=fake_request):
        created = await client.create_recipe(
            name="Restjes",
            ingredients="Restjes pasta\nKaas",
            directions="Opwarmen in pan",
        )

    # Immediately in cache
    assert created["uid"] in client._recipe_cache
    assert client._recipe_cache[created["uid"]]["name"] == "Restjes"
    assert client._cache_ready.is_set()
    assert client._recipe_index_fingerprint == ""


# ---------------------------------------------------------------------------
# 2. Strict matching in plan_meals (prevents "Restjes" -> "Wentelteefjes")
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_plan_meals_rejects_weak_fuzzy_match(client):
    """'Restjes' must NOT match 'Wentelteefjes' when Restjes is missing."""
    client._recipe_cache = {
        "REC-WENTEL": {"uid": "REC-WENTEL", "name": "Wentelteefjes", "in_trash": False},
        "REC-LASAGNA": {"uid": "REC-LASAGNA", "name": "Lasagna Bolognese", "in_trash": False},
    }
    client._cache_ready.set()
    client.refresh_recipe_cache = AsyncMock(return_value=0)

    # Attempting to plan "Restjes" should raise RecipeNotFoundError, not schedule Wentelteefjes
    with pytest.raises(RecipeNotFoundError) as exc_info:
        await client.plan_meals([
            {"recipe_name_or_id": "Restjes", "date": "2026-10-22", "meal_type": "dinner"}
        ])
    assert "I can't find a recipe called 'Restjes'" in str(exc_info.value)


@pytest.mark.asyncio
async def test_plan_meals_finds_exact_match_or_uid(client):
    client._recipe_cache = {
        "REC-RESTJES": {"uid": "REC-RESTJES", "name": "Restjes", "in_trash": False},
    }
    client._cache_ready.set()
    client.refresh_recipe_cache = AsyncMock(return_value=0)
    post_calls = []

    async def fake_request(method, endpoint, **kwargs):
        if method == "POST" and endpoint == "/sync/meals":
            post_calls.append((method, endpoint, kwargs))
            return {"result": True}
        raise AssertionError(endpoint)

    client._make_authenticated_request = fake_request

    # Plan by name
    res1 = await client.plan_meals([
        {"recipe_name_or_id": "restjes", "date": "2026-10-22", "meal_type": "dinner"}
    ])
    assert len(res1) == 1
    assert res1[0]["name"] == "Restjes"

    # Plan by UID
    res2 = await client.plan_meals([
        {"recipe_name_or_id": "REC-RESTJES", "date": "2026-10-23", "meal_type": "lunch"}
    ])
    assert len(res2) == 1
    assert res2[0]["name"] == "Restjes"


@pytest.mark.asyncio
async def test_plan_meals_meal_name_without_recipe(client):
    """A meal_name is planned as-is with recipe_uid None; no recipe lookup."""
    client.refresh_recipe_cache = AsyncMock(side_effect=AssertionError("no refresh needed"))
    sent = []
    client._gzip_json = lambda objs: sent.extend(objs) or b""
    client._make_authenticated_request = AsyncMock(return_value={"result": True})

    res = await client.plan_meals([
        {"meal_name": "Pizza", "date": "2026-12-24", "meal_type": "dinner"}
    ])
    assert res[0]["name"] == "Pizza"
    assert res[0]["recipe_uid"] is None
    assert sent[0]["name"] == "Pizza"
    assert sent[0]["recipe_uid"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("req", [
    {"date": "2026-12-24"},
    {"recipe_name_or_id": "Restjes", "meal_name": "Restjes", "date": "2026-12-24"},
])
async def test_plan_meals_requires_recipe_xor_meal_name(client, req):
    with pytest.raises(InvalidArgumentError):
        await client.plan_meals([req])


@pytest.mark.asyncio
async def test_plan_meals_unknown_recipe_hints_meal_name(client):
    client._recipe_cache = {}
    client._cache_ready.set()
    client.refresh_recipe_cache = AsyncMock(return_value=0)
    with pytest.raises(RecipeNotFoundError) as exc_info:
        await client.plan_meals([{"recipe_name_or_id": "Restjes", "date": "2026-12-24"}])
    assert "meal_name" in str(exc_info.value)


@pytest.mark.asyncio
async def test_add_grocery_item_with_meal_without_recipe(client):
    """The meal name goes in Paprika's `recipe` field, recipe_uid stays None."""
    client._resolve_list_uid = AsyncMock(return_value="LIST-1")
    sent = []
    client._gzip_json = lambda objs: sent.extend(objs) or b""
    client._make_authenticated_request = AsyncMock(return_value={"result": True})

    await client.add_grocery_item(name="mozzarella", ingredient="mozzarella", aisle="Dairy", meal="Pizza")
    assert sent[0]["recipe"] == "Pizza"
    assert sent[0]["recipe_uid"] is None


# ---------------------------------------------------------------------------
# 3. Entry IDs in get_plan output
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_plan_server_includes_entry_ids(client):
    today_str = date.today().strftime("%Y-%m-%d")
    mock_meals = [
        {
            "uid": "MEAL-UID-12345",
            "recipe_uid": "REC-1",
            "name": "Kip Kerrie",
            "date": f"{today_str} 00:00:00",
            "type": 2,
            "deleted": False,
            "order_flag": 0,
        }
    ]
    client._make_authenticated_request = AsyncMock(return_value={"result": mock_meals})

    with patch("src.server._client_or_raise", return_value=client):
        output = await server.get_plan(days_back=1, days_ahead=1)
        assert "[id: MEAL-UID-12345]" in output
        assert "Kip Kerrie" in output


# ---------------------------------------------------------------------------
# 4. delete_planned_meal and move_planned_meal
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_planned_meal_by_entry_id(client):
    meals = [
        {"uid": "MEAL-1", "recipe_uid": "R1", "name": "Pasta", "date": "2026-10-22 00:00:00", "type": 2, "deleted": False},
        {"uid": "MEAL-2", "recipe_uid": "R2", "name": "Salade", "date": "2026-10-23 00:00:00", "type": 1, "deleted": False},
    ]
    post_calls = []

    async def fake_request(method, endpoint, **kwargs):
        if method == "GET" and endpoint == "/sync/meals":
            return {"result": meals}
        if method == "POST" and endpoint == "/sync/meals":
            post_calls.append((method, endpoint, kwargs))
            return {"result": True}
        raise AssertionError(f"Unexpected: {method} {endpoint}")

    client._make_authenticated_request = fake_request

    result = await client.delete_planned_meal(entry_id="MEAL-1")
    assert result["uid"] == "MEAL-1"
    assert result["name"] == "Pasta"
    assert len(post_calls) == 1


@pytest.mark.asyncio
async def test_delete_planned_meal_by_date_and_type(client):
    meals = [
        {"uid": "MEAL-1", "recipe_uid": "R1", "name": "Pasta", "date": "2026-10-22 00:00:00", "type": 2, "deleted": False},
        {"uid": "MEAL-2", "recipe_uid": "R2", "name": "Salade", "date": "2026-10-22 00:00:00", "type": 1, "deleted": False},
    ]

    async def fake_request(method, endpoint, **kwargs):
        if method == "GET" and endpoint == "/sync/meals":
            return {"result": meals}
        if method == "POST" and endpoint == "/sync/meals":
            return {"result": True}
        raise AssertionError(endpoint)

    client._make_authenticated_request = fake_request

    # Multiple on same date without slot -> ambiguous
    with pytest.raises(AmbiguousMatchError):
        await client.delete_planned_meal(date="2026-10-22")

    # With slot specified -> exact match
    res = await client.delete_planned_meal(date="2026-10-22", meal_type="dinner")
    assert res["uid"] == "MEAL-1"
    assert res["name"] == "Pasta"


@pytest.mark.asyncio
async def test_move_planned_meal(client):
    meals = [
        {"uid": "MEAL-1", "recipe_uid": "R1", "name": "Pasta", "date": "2026-10-22 00:00:00", "type": 2, "deleted": False},
    ]

    async def fake_request(method, endpoint, **kwargs):
        if method == "GET" and endpoint == "/sync/meals":
            return {"result": meals}
        if method == "POST" and endpoint == "/sync/meals":
            return {"result": True}
        raise AssertionError(endpoint)

    client._make_authenticated_request = fake_request

    res = await client.move_planned_meal(entry_id="MEAL-1", to_date="2026-10-25", to_meal_type="lunch")
    assert res["uid"] == "MEAL-1"
    assert res["date"] == "2026-10-25"
    assert res["meal_type"] == "lunch"


# ---------------------------------------------------------------------------
# 5. Grocery auto-categorization
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_categorize_grocery_item_keywords(client):
    client._aisle_cache = {}

    assert await client.categorize_grocery_item("bananen") == "Produce"
    assert await client.categorize_grocery_item("kipfilet") == "Meat"
    assert await client.categorize_grocery_item("halfvolle melk") == "Dairy"
    assert await client.categorize_grocery_item("stokbrood") == "Breads and Cereals"
    assert await client.categorize_grocery_item("spaghetti") == "Pasta, Rice and Beans"
    assert await client.categorize_grocery_item("olijfolie") == "Oils and Dressings"
    assert await client.categorize_grocery_item("chocolade") == "Snacks"
    assert await client.categorize_grocery_item("toiletpapier") == "Schoonmaak"
    # Compound Dutch recipe ingredient lines (feedback [4d3b4399])
    assert await client.categorize_grocery_item("520 g verse kabeljauwhaasjes") == "Meat"
    assert await client.categorize_grocery_item("800 g ribrunderlappen") == "Meat"
    assert await client.categorize_grocery_item("300 g half-om-halfgehakt") == "Meat"
    assert await client.categorize_grocery_item("1 kg aardappelpartjes met schil") == "Produce"
    assert await client.categorize_grocery_item("380 g tastytom-trostomaten") == "Produce"
    assert await client.categorize_grocery_item("2 venkelknollen") == "Produce"
    assert await client.categorize_grocery_item("300 g winterpenen") == "Produce"
    assert await client.categorize_grocery_item("2 el gedroogde Provençaalse kruiden") == "Spices and Seasonings"
    assert await client.categorize_grocery_item("2 eetlepels picadillo- of tacokruiden") == "Spices and Seasonings"
    assert await client.categorize_grocery_item("1 kipbouillontablet") == "Spices and Seasonings"
    assert await client.categorize_grocery_item("knoflookpoeder") == "Spices and Seasonings"
    assert await client.categorize_grocery_item("300 g biologische volkorenfusilli") == "Pasta, Rice and Beans"
    assert await client.categorize_grocery_item("mienoedels zonder ei") == "Pasta, Rice and Beans"
    assert await client.categorize_grocery_item("4 hamburger broodjes") == "Breads and Cereals"
    assert await client.categorize_grocery_item("100 g geraspte emmentaler") == "Dairy"
    assert await client.categorize_grocery_item("400 g gepelde tomaten in blik") == "Canned and Jar Goods"
    # Unknown item defaults to Miscellaneous, never empty
    assert await client.categorize_grocery_item("onbekenddingxyz") == "Miscellaneous"


@pytest.mark.asyncio
async def test_categorize_ignores_cached_miscellaneous(client):
    """Past grocery items with aisle='Miscellaneous' must not poison the aisle cache."""
    past = [
        {"uid": "G1", "name": "knoflook", "ingredient": "knoflook", "aisle": "Miscellaneous", "purchased": True},
        {"uid": "G2", "name": "kip", "ingredient": "kip", "aisle": "Miscellaneous", "purchased": True},
        {"uid": "G3", "name": "speciale delicatesse", "ingredient": "speciale delicatesse", "aisle": "Deli", "purchased": True},
    ]
    client.get_groceries = AsyncMock(return_value=past)

    assert await client.categorize_grocery_item("knoflook") == "Produce"
    assert await client.categorize_grocery_item("kip") == "Meat"
    assert await client.categorize_grocery_item("speciale delicatesse") == "Deli"


@pytest.mark.asyncio
async def test_add_recipes_skips_plain_water_but_keeps_specialty_water(client):
    """Plain water lines are skipped when adding recipes, while kokoswater/bruiswater are kept."""
    client._aisle_cache = {}
    client._recipe_cache = {
        "R-WATER": {
            "uid": "R-WATER",
            "name": "Stoof met Water",
            "ingredients": (
                "800 g ribrunderlappen\n"
                "100 ml kokend water\n"
                "150 ml heet water\n"
                "1¼ liter kraanwater\n"
                "3 el water\n"
                "1 tl ijskoud water\n"
                "2 cups boiling water\n"
                "tap water\n"
                "200 ml kokoswater\n"
                "1 el rozenwater\n"
                "bruiswater\n"
                "mineraalwater\n"
                "tonic water\n"
            ),
            "in_trash": False,
        }
    }
    client._cache_ready.set()
    client.refresh_recipe_cache = AsyncMock(return_value=0)

    async def fake_request(method, endpoint, **kwargs):
        if method == "GET" and "grocerylists" in endpoint:
            return {"result": [{"uid": "L1", "name": "Default", "is_default": True}]}
        if method == "POST" and "groceries" in endpoint:
            return {"result": True}
        raise AssertionError(endpoint)

    client._make_authenticated_request = fake_request

    res = await client.add_recipes_to_grocery_list(["Stoof met Water"])
    added_names = [item["name"] for item in res["items"]]
    assert added_names == [
        "800 g ribrunderlappen",
        "200 ml kokoswater",
        "1 el rozenwater",
        "bruiswater",
        "mineraalwater",
        "tonic water",
    ]
    assert len(res["skipped_items"]) == 7
    assert "100 ml kokend water" in res["skipped_items"]
    assert "150 ml heet water" in res["skipped_items"]
    assert "1¼ liter kraanwater" in res["skipped_items"]


@pytest.mark.asyncio
async def test_get_groceries_and_get_aisles_include_aisle_names(client):
    groceries = [
        {"uid": "G1", "name": "Bananen", "aisle": "Produce", "list_uid": "L1", "purchased": False},
        {"uid": "G2", "name": "Oude kaas", "aisle": "Kaasboer", "list_uid": "L1", "purchased": False},
    ]
    client.get_groceries = AsyncMock(return_value=groceries)

    with patch("src.server._client_or_raise", return_value=client):
        out = await server.get_groceries(include_purchased=False)
        assert "Known aisles:" in out
        assert "Produce" in out
        assert "Kaasboer" in out
        assert "Spices and Seasonings" in out

        aisles_res = await server.get_aisles()
        assert "Produce" in aisles_res["aisles"]
        assert "Kaasboer" in aisles_res["aisles"]
        assert "Meat" in aisles_res["aisles"]


@pytest.mark.asyncio
async def test_add_grocery_item_assigns_aisle_when_empty(client):
    client._aisle_cache = {}
    posted = []

    async def fake_request(method, endpoint, **kwargs):
        if method == "GET" and "grocerylists" in endpoint:
            return {"result": [{"uid": "L1", "name": "Default", "is_default": True}]}
        if method == "POST" and "groceries" in endpoint:
            posted.append(kwargs)
            return {"result": True}
        raise AssertionError(endpoint)

    client._make_authenticated_request = fake_request

    item = await client.add_grocery_item(name="wortels", ingredient="wortels", aisle="")
    assert item["aisle"] == "Produce"


# ---------------------------------------------------------------------------
# 6. update_grocery_item and update_grocery_items
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_update_grocery_item(client):
    groceries = [
        {"uid": "G1", "name": "Appels", "ingredient": "Appels", "aisle": "", "quantity": "1kg", "list_uid": "L1", "purchased": False},
    ]

    async def fake_request(method, endpoint, **kwargs):
        if method == "GET" and "groceries" in endpoint:
            return {"result": groceries}
        if method == "GET" and "grocerylists" in endpoint:
            return {"result": [{"uid": "L1", "name": "Default", "is_default": True}]}
        if method == "POST" and "groceries" in endpoint:
            return {"result": True}
        raise AssertionError(endpoint)

    client._make_authenticated_request = fake_request

    updated = await client.update_grocery_item(item_name_or_id="G1", aisle="Produce", quantity="2kg")
    assert updated["aisle"] == "Produce"
    assert updated["quantity"] == "2kg"
    assert updated["name"] == "Appels"


@pytest.mark.asyncio
async def test_update_grocery_items_bulk(client):
    groceries = [
        {"uid": "G1", "name": "Appels", "ingredient": "Appels", "aisle": "", "list_uid": "L1", "purchased": False},
        {"uid": "G2", "name": "Biefstuk", "ingredient": "Biefstuk", "aisle": "", "list_uid": "L1", "purchased": False},
    ]

    async def fake_request(method, endpoint, **kwargs):
        if method == "GET" and "groceries" in endpoint:
            return {"result": groceries}
        if method == "GET" and "grocerylists" in endpoint:
            return {"result": [{"uid": "L1", "name": "Default", "is_default": True}]}
        if method == "POST" and "groceries" in endpoint:
            return {"result": True}
        raise AssertionError(endpoint)

    client._make_authenticated_request = fake_request

    results = await client.update_grocery_items([
        {"item_name_or_id": "G1", "aisle": "Produce"},
        {"item_name_or_id": "G2", "aisle": "Meat"},
    ])
    assert len(results) == 2
    assert results[0]["aisle"] == "Produce"
    assert results[1]["aisle"] == "Meat"
