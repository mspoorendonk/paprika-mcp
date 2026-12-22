"""
Paprika MCP server.

Exposes recipe + grocery tools for voice agents (or any MCP client) backed by a
Paprika account:

  - create_recipe / update_recipe / update_recipe_partial
  - list_recipes
  - get_groceries / add_grocery_item / remove_grocery_item
  - GetUsageStats (audit read-back)
  - submit_feedback (client feedback for the developer, shared MCP standard section 10)

Architecture mirrors movie-mcp (see system-administration/mcp-on-lan/specs.md):
high-level FastMCP with `@mcp.tool()` + `@audit.audited(...)` decorators, and a
single process that serves two HTTP listeners (OAuth behind nginx + an optional
unauthenticated LAN listener for Home Assistant). See §5.1.

Transports:
  - stdio (default) for local / MCP Inspector use
  - Streamable HTTP (--http) for remote access behind a reverse proxy

In HTTP mode the primary listener is an OAuth 2.0 Authorization Server
(src/oauth_app.py, Google-delegated login). Add --lan-host/--lan-port for the
no-auth LAN listener; --no-auth makes the primary listener itself unauthenticated.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import sys
from typing import Annotated, Optional

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, Field

import audit
import feedback as feedback_store
import oauth_app
from config import get_config
from paprika_client import (
    STANDARD_AISLES,
    PaprikaAPIError,
    PaprikaClient,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Whether we run as an HTTP server; decides if FastMCP owns the stdio lifespan
# (data warm-up) or _serve_http() does (so both listeners share one warm-up).
_HTTP_MODE = "--http" in sys.argv

# The Paprika client is created once in run_server() (it needs credentials from
# config) and shared by every tool. Authentication is lazy: the first tool call
# triggers it, so the server stays responsive even if Paprika is down at start.
_client: PaprikaClient | None = None


@contextlib.asynccontextmanager
async def _stdio_lifespan(server):
    """stdio-mode lifespan: warm the recipe cache, close the client on exit."""
    warmup = asyncio.create_task(_client.warm_up_cache())
    try:
        yield
    finally:
        warmup.cancel()
        try:
            await warmup
        except (asyncio.CancelledError, Exception):
            pass
        await _client.close()


mcp = MCPServer("Paprika",
    lifespan=None if _HTTP_MODE else _stdio_lifespan,
)


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------

def _error_result(exc: PaprikaAPIError, tool_name: str) -> CallToolResult:
    """Map a typed PaprikaAPIError to a voice-assistant-friendly tool result.

    `isError=True` tells the LLM this was a failure (so it can branch instead of
    treating the message as success). The stable category code goes in
    `structuredContent.code`; any extra context (candidates, available_lists, …)
    is merged alongside. FastMCP passes a returned CallToolResult through
    unchanged, so this preserves the same contract the low-level server gave.
    """
    structured = {"code": exc.code, **exc.extra}
    logger.warning("Tool %s returned %s: %s", tool_name, exc.code, exc)
    return CallToolResult(
        is_error=True,
        content=[TextContent(type="text", text=str(exc))],
        structured_content=structured,
    )


def _tool_errors(fn):
    """Decorator: turn typed PaprikaAPIErrors into structured isError results.

    Wraps a tool body so any PaprikaAPIError (auth, unreachable, rate-limited,
    not-found, ambiguous, invalid-argument, generic) becomes an isError=True
    result, and any genuinely unexpected exception becomes a generic one without
    leaking a stack trace. See specs.md §9 (error contract).
    """
    from functools import wraps

    @wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except PaprikaAPIError as e:
            return _error_result(e, fn.__name__)
        except Exception:
            logger.exception("Unexpected error in tool %s", fn.__name__)
            return _error_result(
                PaprikaAPIError(
                    "Something went wrong on my side. I've logged the details."
                ),
                fn.__name__,
            )

    return wrapper


def _client_or_raise() -> PaprikaClient:
    if _client is None:  # pragma: no cover - only if a tool runs before startup
        raise PaprikaAPIError("The recipe service isn't ready yet.")
    return _client


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
@audit.audited("create_recipe")
@_tool_errors
async def create_recipe(
    name: Annotated[str, Field(description="The name of the recipe")],
    ingredients: Annotated[str, Field(description="Recipe ingredients, one per line")],
    directions: Annotated[str, Field(description="Cooking directions/instructions")],
    description: Annotated[str, Field(description="Optional recipe description")] = "",
    notes: Annotated[str, Field(description="Optional cooking notes")] = "",
    servings: Annotated[str, Field(description="Number of servings")] = "",
    prep_time: Annotated[str, Field(description="Preparation time (e.g. '15 mins')")] = "",
    cook_time: Annotated[str, Field(description="Cooking time (e.g. '30 mins')")] = "",
    difficulty: Annotated[str, Field(description="Difficulty level (Easy, Medium, Hard)")] = "",
):
    """Create a new recipe in Paprika."""
    result = await _client_or_raise().create_recipe(
        name=name, ingredients=ingredients, directions=directions,
        description=description, notes=notes, servings=servings,
        prep_time=prep_time, cook_time=cook_time, difficulty=difficulty,
    )
    return f"Successfully created recipe '{result['name']}' with UID: {result['uid']}"


@mcp.tool()
@audit.audited("update_recipe")
@_tool_errors
async def update_recipe(
    uid: Annotated[str, Field(description="The UID of the recipe to update")],
    name: Annotated[str, Field(description="The name of the recipe")],
    ingredients: Annotated[str, Field(description="Recipe ingredients, one per line")],
    directions: Annotated[str, Field(description="Cooking directions/instructions")],
    description: Annotated[str, Field(description="Recipe description")] = "",
    notes: Annotated[str, Field(description="Cooking notes")] = "",
    servings: Annotated[str, Field(description="Number of servings")] = "",
    prep_time: Annotated[str, Field(description="Preparation time")] = "",
    cook_time: Annotated[str, Field(description="Cooking time")] = "",
    difficulty: Annotated[str, Field(description="Difficulty level")] = "",
):
    """Update an existing recipe in Paprika (full replace of the given fields)."""
    result = await _client_or_raise().update_recipe(
        uid=uid, name=name, ingredients=ingredients, directions=directions,
        description=description, notes=notes, servings=servings,
        prep_time=prep_time, cook_time=cook_time, difficulty=difficulty,
    )
    return f"Successfully updated recipe '{result['name']}'"


@mcp.tool()
@audit.audited("update_recipe_partial")
@_tool_errors
async def update_recipe_partial(
    uid: Annotated[str, Field(description="The UID of the recipe to update")],
    name: Annotated[Optional[str], Field(description="The name of the recipe")] = None,
    ingredients: Annotated[Optional[str], Field(description="Recipe ingredients, one per line")] = None,
    directions: Annotated[Optional[str], Field(description="Cooking directions/instructions")] = None,
    description: Annotated[Optional[str], Field(description="Recipe description")] = None,
    notes: Annotated[Optional[str], Field(description="Cooking notes")] = None,
    servings: Annotated[Optional[str], Field(description="Number of servings")] = None,
    prep_time: Annotated[Optional[str], Field(description="Preparation time")] = None,
    cook_time: Annotated[Optional[str], Field(description="Cooking time")] = None,
    difficulty: Annotated[Optional[str], Field(description="Difficulty level")] = None,
):
    """Partially update an existing recipe in Paprika (only the fields given)."""
    fields = {
        k: v
        for k, v in {
            "name": name, "ingredients": ingredients, "directions": directions,
            "description": description, "notes": notes, "servings": servings,
            "prep_time": prep_time, "cook_time": cook_time, "difficulty": difficulty,
        }.items()
        if v is not None
    }
    result = await _client_or_raise().update_recipe_partial(uid=uid, **fields)
    return f"Successfully updated recipe '{result['name']}' (partial update)"


@mcp.tool()
@audit.audited("list_recipes")
@_tool_errors
async def list_recipes(
    query: Annotated[str, Field(
        description="Case-insensitive substring filter applied to both recipe name "
                    "and ingredients. Returns all non-trashed recipes when omitted.",
    )] = "",
    names_only: Annotated[bool, Field(
        description="When true, return only uid and name per recipe (compact, low "
                    "token cost — good for browsing and searching). When false "
                    "(default), return the full recipe including ingredients, "
                    "description, notes, times, and servings.",
    )] = False,
    limit: Annotated[int, Field(description="Maximum number of recipes to return after filtering")] = 50,
):
    """List recipes from Paprika, served from the in-memory cache.

    Pass ``query`` to filter by name or ingredient. Pass ``names_only=true``
    when you only need recipe names (e.g. to browse or search) — this keeps
    the response compact and avoids sending unnecessary ingredient text.
    Omit both to get the full catalogue with all details.
    """
    recipes = await _client_or_raise().list_recipes(limit=limit, query=query)
    if not recipes:
        msg = (
            f"No recipes found matching '{query}'."
            if query
            else "No recipes found in your Paprika account."
        )
        return msg

    if names_only:
        lines = "\n".join(
            f"• {r['name']} (UID: {r['uid']})" for r in recipes
        )
        header = (
            f"Found {len(recipes)} recipes matching '{query}':\n\n"
            if query
            else f"Found {len(recipes)} recipes:\n\n"
        )
        return header + lines

    # Full detail output
    recipe_text = (
        f"Found {len(recipes)} recipes matching '{query}':\n\n"
        if query
        else f"Found {len(recipes)} recipes:\n\n"
    )
    for recipe in recipes:
        recipe_text += f"• **{recipe['name']}**\n"
        recipe_text += f"  UID: {recipe['uid']}\n"
        if recipe.get("description"):
            recipe_text += f"  Description: {recipe['description']}\n"
        if recipe.get("servings"):
            recipe_text += f"  Servings: {recipe['servings']}\n"
        if recipe.get("prep_time") or recipe.get("cook_time"):
            times = []
            if recipe.get("prep_time"):
                times.append(f"Prep: {recipe['prep_time']}")
            if recipe.get("cook_time"):
                times.append(f"Cook: {recipe['cook_time']}")
            recipe_text += f"  Time: {', '.join(times)}\n"
        if recipe.get("ingredients"):
            ingredients_preview = "\n    ".join(recipe["ingredients"].split("\n"))
            recipe_text += f"  Ingredients:\n    {ingredients_preview}\n"
        recipe_text += "\n"
    return recipe_text


@mcp.tool()
@audit.audited("get_groceries")
@_tool_errors
async def get_groceries(
    include_purchased: Annotated[bool, Field(
        description="Set true to also include items already checked off as "
                    "purchased. Defaults to false (unchecked items only, since "
                    "the list accumulates hundreds of checked-off items).",
    )] = False,
):
    """List grocery items on the Paprika grocery list (unchecked by default), along with known aisle names."""
    groceries = await _client_or_raise().get_groceries(include_purchased=include_purchased)
    known_aisles = sorted(
        set(STANDARD_AISLES)
        | {(g.get("aisle") or "").strip() for g in groceries if (g.get("aisle") or "").strip()}
    )
    aisles_footer = f"Known aisles: {', '.join(known_aisles)}"
    if not groceries:
        empty_msg = (
            "No groceries found in your Paprika account."
            if include_purchased
            else "No unchecked groceries on your Paprika list."
        )
        return f"{empty_msg}\n\n{aisles_footer}"

    header = (
        f"Found {len(groceries)} groceries"
        if include_purchased
        else f"Found {len(groceries)} unchecked groceries"
    )
    grocery_text = f"{header}:\n\n"
    for item in groceries:
        purchased_mark = "[x]" if item.get("purchased") else "[ ]"
        grocery_text += f"{purchased_mark} **{item.get('name', 'Unknown')}**\n"
        grocery_text += f"  UID: {item.get('uid')}\n"
        grocery_text += f"  List UID: {item.get('list_uid')}\n"
        if item.get("quantity"):
            grocery_text += f"  Quantity: {item.get('quantity')}\n"
        if item.get("aisle"):
            grocery_text += f"  Aisle: {item.get('aisle')}\n"
        grocery_text += "\n"
    grocery_text += aisles_footer
    return grocery_text


@mcp.tool()
@audit.audited("get_aisles")
@_tool_errors
async def get_aisles() -> dict:
    """Return the list of valid / in-use Paprika grocery aisle names for this account."""
    aisles = await _client_or_raise().get_aisles()
    return {"aisles": aisles}


@mcp.tool()
@audit.audited("add_grocery_item")
@_tool_errors
async def add_grocery_item(
    name: Annotated[str, Field(description="The display name of the grocery item")],
    ingredient: Annotated[str, Field(description="The matched ingredient name (usually identical to name)")],
    quantity: Annotated[str, Field(description="Quantity info (e.g. '1', '500g', '2 cups')")] = "",
    instruction: Annotated[str, Field(description="Additional instructions for the item, shown on the grocery list")] = "",
    aisle: Annotated[str, Field(description="Grocery section/aisle")] = "",
    list_name_or_id: Annotated[str, Field(description="Name or ID of the list to add to (default list if omitted)")] = "",
    meal: Annotated[str, Field(
        description="Optional name of the meal this item is for (e.g. 'Pizza'). "
                    "Needs no recipe in Paprika; shown with the item on the grocery list.",
    )] = "",
):
    """Add a new item to the Paprika grocery list."""
    result = await _client_or_raise().add_grocery_item(
        name=name, ingredient=ingredient, quantity=quantity,
        instruction=instruction, aisle=aisle,
        list_name_or_id=list_name_or_id or None,
        meal=meal or None,
    )
    return (
        f"Successfully created grocery '{result['name']}' with UID: "
        f"{result['uid']} on list: {result.get('list_uid')}"
    )


@mcp.tool()
@audit.audited("remove_grocery_item")
@_tool_errors
async def remove_grocery_item(
    item_name_or_id: Annotated[str, Field(
        description="The UID or name of the grocery item to remove (exact UID, "
                    "exact name, or unambiguous substring)",
    )],
    list_name_or_id: Annotated[Optional[str], Field(
        description="Name or ID of the list to confine the search to "
                    "(searches all lists if omitted)",
    )] = None,
):
    """Remove a grocery item from the active shopping list by checking it off.

    The item is NOT permanently deleted — it stays in the list's purchased/
    history section so the user can un-check or re-add it later. This is what
    users mean by "remove from my shopping list". Only currently-unpurchased
    items are considered. Searches across all the user's grocery lists by
    default; pass `list_name_or_id` to confine the search. The matcher is
    conservative: it requires an exact UID, case-insensitive exact name, or
    unambiguous substring match. If multiple items match, the call returns an
    error listing candidates so you can disambiguate by UID.
    """
    removed = await _client_or_raise().remove_grocery_item(
        item_name_or_id=item_name_or_id,
        list_name_or_id=list_name_or_id,
    )
    return (
        f"Marked '{removed['name']}' (UID {removed['uid']}) as purchased on list "
        f"{removed['list_uid']}. The item remains in Paprika's purchased history "
        f"and can be un-checked or re-added later."
    )


@mcp.tool()
@audit.audited("add_recipes_to_grocery_list")
@_tool_errors
async def add_recipes_to_grocery_list(
    recipes: Annotated[list[str], Field(
        description="List of recipe names or UIDs to add. Resolved from the recipe "
                    "cache: exact UID, case-insensitive exact name, or unambiguous "
                    "substring match.",
    )],
    list_name_or_id: Annotated[str, Field(
        description="Name or UID of the grocery list to add the ingredients to. "
                    "Uses the account's default list when omitted.",
    )] = "",
):
    """Add all ingredients of one or more recipes to the grocery list in one step.

    Resolves the recipes by name or UID from the cache, then sends every
    non-empty ingredient line as a grocery item in a single bulk POST to
    Paprika. Each item is linked to the recipe via its ``recipe_uid`` so the
    Paprika app groups them under the recipe name in its shopping view — the
    same behaviour as using the in-app \"Add to Grocery List\" button.
    """
    result = await _client_or_raise().add_recipes_to_grocery_list(
        recipe_names_or_ids=recipes,
        list_name_or_id=list_name_or_id or None,
    )
    names_str = ", ".join(f"'{n}'" for n in result['recipe_names'])
    skipped = result.get("skipped_items") or []
    skipped_note = (
        f" Skipped {len(skipped)} plain water line(s): {', '.join(skipped)}."
        if skipped
        else ""
    )
    return (
        f"Added {result['item_count']} ingredients for "
        f"{names_str} to your grocery list "
        f"(list UID: {result['list_uid']}). "
        f"They are grouped under the recipe name in the Paprika app.{skipped_note}"
    )


class GroceryUpdate(BaseModel):
    item_name_or_id: str = Field(description="UID or name of the grocery item to update.")
    aisle: Optional[str] = Field(default=None, description="New aisle / supermarket category.")
    name: Optional[str] = Field(default=None, description="New name or ingredient line.")
    quantity: Optional[str] = Field(default=None, description="New quantity string.")
    instruction: Optional[str] = Field(default=None, description="New instruction note.")
    purchased: Optional[bool] = Field(default=None, description="Purchased / checked status.")
    list_name_or_id: Optional[str] = Field(default=None, description="Target list to move item to.")


@mcp.tool()
@audit.audited("update_grocery_item")
@_tool_errors
async def update_grocery_item(
    item_name_or_id: Annotated[str, Field(
        description="The UID or name of the grocery item to update (exact UID, "
                    "exact name, or unambiguous substring).",
    )],
    aisle: Annotated[Optional[str], Field(
        description="New aisle / supermarket section name (e.g. 'Produce', 'Dairy', 'Meat', 'Bakery', 'Snacks', etc.).",
    )] = None,
    name: Annotated[Optional[str], Field(
        description="New display name or ingredient line for the grocery item.",
    )] = None,
    quantity: Annotated[Optional[str], Field(
        description="New quantity string (e.g. '500g', '2 stuks').",
    )] = None,
    instruction: Annotated[Optional[str], Field(
        description="New instruction note for the item.",
    )] = None,
    list_name_or_id: Annotated[Optional[str], Field(
        description="Target grocery list name or UID to move the item to.",
    )] = None,
    purchased: Annotated[Optional[bool], Field(
        description="Set to true to mark purchased/checked, or false to put back on the active list.",
    )] = None,
) -> str:
    """Update properties of an existing grocery item (such as aisle/category, name, quantity, or list).

    Use this tool whenever the user or assistant wants to re-categorize a grocery item into a specific aisle
    ("Move eggs to Dairy", "Change aisle of apples to Produce"), rename an item, or update quantities.
    """
    res = await _client_or_raise().update_grocery_item(
        item_name_or_id=item_name_or_id,
        aisle=aisle,
        name=name,
        quantity=quantity,
        instruction=instruction,
        list_name_or_id=list_name_or_id,
        purchased=purchased,
    )
    details = []
    if res.get("aisle"):
        details.append(f"aisle: {res['aisle']}")
    if res.get("quantity"):
        details.append(f"quantity: {res['quantity']}")
    detail_str = f" ({', '.join(details)})" if details else ""
    return f"Updated '{res['name']}' (UID {res['uid']}){detail_str} on list {res['list_uid']}."


@mcp.tool()
@audit.audited("update_grocery_items")
@_tool_errors
async def update_grocery_items(
    updates: Annotated[list[GroceryUpdate], Field(
        description="List of grocery updates to apply in a single batch.",
    )],
    list_name_or_id: Annotated[Optional[str], Field(
        description="Default target list name or UID for items that do not specify one.",
    )] = None,
) -> str:
    """Batch-update multiple grocery items in a single request (e.g. assigning aisles in bulk).

    Use this tool when multiple items need category/aisle or quantity adjustments at once.
    """
    raw_updates = [u.model_dump(exclude_unset=True) for u in updates]
    results = await _client_or_raise().update_grocery_items(
        updates=raw_updates,
        list_name_or_id=list_name_or_id,
    )
    return f"Updated {len(results)} grocery items in bulk."


class MealRequest(BaseModel):
    recipe_name_or_id: Optional[str] = Field(
        default=None,
        description="Name or UID of the recipe to schedule. Give this or meal_name."
    )
    meal_name: Optional[str] = Field(
        default=None,
        description="Name of a meal to schedule without a recipe (e.g. 'Pizza', "
                    "'Restjes', 'Uit eten'). Give this or recipe_name_or_id."
    )
    date: str = Field(
        description="Date to schedule the meal, in YYYY-MM-DD format (e.g. '2026-07-05')."
    )
    meal_type: str = Field(
        default="dinner",
        description="Meal slot: 'breakfast', 'lunch', 'dinner' (default), or 'snack'."
    )

@mcp.tool()
@audit.audited("plan_meals")
@_tool_errors
async def plan_meals(
    meals: Annotated[list[MealRequest], Field(
        description="List of meals to schedule. Each requires a recipe or a meal name, "
                    "a date, and an optional meal_type.",
    )],
):
    """Schedule one or more meals in the Paprika meal planner.

    A meal is a recipe (resolved strictly by name or UID from the cache) or
    just a meal name without a recipe. Each is added on the given date as the
    specified meal type. All meals are sent in a single bulk POST to Paprika.
    """
    requests = [m.model_dump() for m in meals]
    results = await _client_or_raise().plan_meals(requests)
    
    if not results:
        return "No meals were provided to schedule."
        
    lines = []
    for r in results:
        no_recipe = "" if r["recipe_uid"] else " (no recipe)"
        lines.append(f"- '{r['name']}'{no_recipe} as {r['meal_type']} on {r['date']}")
        
    return f"Scheduled {len(results)} meals:\n" + "\n".join(lines)


@mcp.tool()
@audit.audited("get_plan")
@_tool_errors
async def get_plan(
    days_back: Annotated[int, Field(
        default=30,
        ge=0,
        le=365,
        description="Number of past days to look back for meals eaten. Defaults to 30 days.",
    )] = 30,
    days_ahead: Annotated[int, Field(
        default=14,
        ge=0,
        le=365,
        description="Number of future days to look ahead for planned meals. Defaults to 14 days.",
    )] = 14,
) -> str:
    """Get meal plan entries from Paprika across past days (history) and upcoming days (plans).

    Use this tool whenever the user asks about meal history ("What did I eat this week?",
    "When did we last have curry?", "Did I eat pizza recently?") or future meal plans
    ("What's for dinner tomorrow?", "What meals are planned?").

    Defaults are designed to be practical: 30 days in the past (to check recent meal history)
    and 14 days in the future (to cover the next two weeks of planning). You can set
    days_back=0 to only look at upcoming meals, or days_ahead=0 to only look at past meals.
    """
    from datetime import date, datetime, timedelta
    today = date.today()
    meals = await _client_or_raise().get_plan(days_back=days_back, days_ahead=days_ahead)

    if not meals:
        start_str = (today - timedelta(days=days_back)).strftime('%Y-%m-%d')
        end_str = (today + timedelta(days=days_ahead)).strftime('%Y-%m-%d')
        return (
            f"No meals found in the meal plan between {start_str} and {end_str} "
            f"({days_back} days back, {days_ahead} days ahead; today is {today.strftime('%Y-%m-%d')})."
        )

    past_lines = []
    upcoming_lines = []

    for m in meals:
        m_date_str = m["date"]
        uid_str = f" [id: {m['uid']}]" if m.get("uid") else ""
        try:
            m_date = datetime.strptime(m_date_str, "%Y-%m-%d").date()
            weekday = m_date.strftime("%A")
            line = f"- {m_date_str} ({weekday}, {m['meal_type']}): {m['name']}{uid_str}"
        except Exception:
            m_date = today
            line = f"- {m_date_str} ({m['meal_type']}): {m['name']}{uid_str}"

        if m_date < today:
            past_lines.append(line)
        elif m_date == today:
            upcoming_lines.append(line + " [TODAY]")
        else:
            upcoming_lines.append(line)

    sections = [f"Meal planner entries (today is {today.strftime('%A, %Y-%m-%d')}):"]
    if past_lines:
        sections.append(f"\nPast meals (last {days_back} days):\n" + "\n".join(past_lines))
    if upcoming_lines:
        sections.append(f"\nUpcoming / today's meals (next {days_ahead} days):\n" + "\n".join(upcoming_lines))

    return "\n".join(sections)


@mcp.tool()
@audit.audited("delete_planned_meal")
@_tool_errors
async def delete_planned_meal(
    entry_id: Annotated[Optional[str], Field(
        description="The entry UID of the planned meal to delete (as shown in '[id: <uid>]' by get_plan). "
                    "Preferred when known, as it identifies the exact entry unambiguously.",
    )] = None,
    date: Annotated[Optional[str], Field(
        description="Date in YYYY-MM-DD format (e.g. '2026-10-22') to locate the planned meal when entry_id is not known.",
    )] = None,
    meal_type: Annotated[Optional[str], Field(
        description="Optional meal slot ('breakfast', 'lunch', 'dinner', 'snack') to disambiguate when multiple meals are planned on the same date.",
    )] = None,
    recipe_name_or_id: Annotated[Optional[str], Field(
        description="Optional recipe name or UID to disambiguate when multiple meals are planned on the same date.",
    )] = None,
) -> str:
    """Remove a planned meal from the Paprika meal planner.

    Use this tool whenever the user wants to delete, cancel, or clear a planned meal
    ("Remove dinner on Friday", "Cancel the curry on Sunday", "Delete this meal plan entry").
    You can specify either the `entry_id` (from `get_plan`) or the `date` (plus optional `meal_type` or `recipe_name_or_id`).
    """
    res = await _client_or_raise().delete_planned_meal(
        entry_id=entry_id,
        date=date,
        meal_type=meal_type,
        recipe_name_or_id=recipe_name_or_id,
    )
    return f"Deleted planned meal '{res['name']}' ({res['meal_type']}) on {res['date']} (entry ID: {res['uid']})."


@mcp.tool()
@audit.audited("move_planned_meal")
@_tool_errors
async def move_planned_meal(
    to_date: Annotated[str, Field(
        description="Target destination date in YYYY-MM-DD format (e.g. '2026-10-25').",
    )],
    to_meal_type: Annotated[Optional[str], Field(
        description="Optional new meal slot ('breakfast', 'lunch', 'dinner', 'snack'). Defaults to keeping the current meal type.",
    )] = None,
    entry_id: Annotated[Optional[str], Field(
        description="The entry UID of the planned meal to move (from get_plan).",
    )] = None,
    date: Annotated[Optional[str], Field(
        description="Current date in YYYY-MM-DD format to locate the meal if entry_id is not known.",
    )] = None,
    meal_type: Annotated[Optional[str], Field(
        description="Current meal slot ('breakfast', 'lunch', 'dinner', 'snack') to disambiguate if entry_id is not known.",
    )] = None,
    recipe_name_or_id: Annotated[Optional[str], Field(
        description="Optional recipe name or UID to disambiguate if entry_id is not known.",
    )] = None,
) -> str:
    """Move or reschedule a planned meal to another date or meal slot.

    Use this tool when the user wants to reschedule or swap meals
    ("Move Friday's dinner to Saturday", "Postpone tonight's pasta to tomorrow").
    """
    res = await _client_or_raise().move_planned_meal(
        to_date=to_date,
        to_meal_type=to_meal_type,
        entry_id=entry_id,
        date=date,
        meal_type=meal_type,
        recipe_name_or_id=recipe_name_or_id,
    )
    return f"Moved planned meal '{res['name']}' to {res['date']} as {res['meal_type']} (entry ID: {res['uid']})."


@mcp.tool()
def GetUsageStats() -> dict:
    """Usage aggregates from the audit log: calls per client, per tool, per day,
    error rate, and last-seen per client."""
    return audit.stats()


@mcp.tool(description=feedback_store.FEEDBACK_TOOL_DESCRIPTION)
@audit.audited("submit_feedback")
async def submit_feedback(
    feedback: Annotated[str, Field(description="What went wrong, is missing or is confusing.")],
    category: Annotated[str, Field(description="bug, wrong_result, missing_feature, confusing or other.")] = "other",
    tool: Annotated[str, Field(description="The tool this is about, if any.")] = "",
    example: Annotated[str, Field(description="The call or answer that showed the problem, if any.")] = "",
) -> dict:
    user, client = oauth_app.current_identity()
    return feedback_store.submit_feedback(feedback, category, tool or None, example or None, user=user, client=client)


def _inline_schema_defs(schema: dict) -> dict:
    """Inline all $ref pointing to #/$defs into a self-contained schema.

    Home Assistant's MCP client uses voluptuous-openapi (v0.3.0), which does
    not resolve JSON Schema $defs / $ref and crashes with:
    ValueError: Invalid schema, missing type
    Inlining the definitions produces a schema that works with voluptuous-openapi,
    probatio, and other OpenAPI/JSON Schema parsers.
    """
    schema = copy.deepcopy(schema)
    defs = schema.pop("$defs", {})
    if not defs:
        return schema

    def _resolve(node):
        if isinstance(node, dict):
            if "$ref" in node and len(node) == 1:
                ref = node["$ref"]
                if ref.startswith("#/$defs/"):
                    def_name = ref[len("#/$defs/"):]
                    if def_name in defs:
                        return _resolve(defs[def_name])
            return {k: _resolve(v) for k, v in node.items()}
        elif isinstance(node, list):
            return [_resolve(item) for item in node]
        return node

    return _resolve(schema)


def _apply_schema_inlining():
    for tool in mcp._tool_manager.list_tools():
        if tool.parameters:
            tool.parameters = _inline_schema_defs(tool.parameters)


# Apply inlining across all registered tools
_apply_schema_inlining()


# ---------------------------------------------------------------------------
# HTTP serving (dual listener) — see specs.md §5.1
# ---------------------------------------------------------------------------

async def _serve_http() -> None:
    import uvicorn
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.types import Receive, Scope, Send

    host = "0.0.0.0"
    port = 8000
    lan_host = None
    lan_port = None
    no_auth = "--no-auth" in sys.argv
    for i, arg in enumerate(sys.argv):
        if arg == "--host" and i + 1 < len(sys.argv):
            host = sys.argv[i + 1]
        elif arg == "--port" and i + 1 < len(sys.argv):
            try:
                port = int(sys.argv[i + 1])
            except ValueError:
                pass
        elif arg == "--lan-host" and i + 1 < len(sys.argv):
            lan_host = sys.argv[i + 1]
        elif arg == "--lan-port" and i + 1 < len(sys.argv):
            try:
                lan_port = int(sys.argv[i + 1])
            except ValueError:
                pass

    mcp_server = mcp._lowlevel_server

    # Streamable HTTP transport — single stateless `/mcp` endpoint.
    session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        stateless=True,
        json_response=False,
    )

    # OAuth2 AS with Google-delegated login (src/oauth_app.py). nginx strips the
    # public /paprika prefix, so we serve at root paths. Built only if some
    # listener requires auth.
    primary_auth = not no_auth
    if primary_auth:
        oauth_provider = oauth_app.PersistentOAuthProvider()
        oauth_sub_app = oauth_app.build_oauth_app(oauth_provider)
    else:
        oauth_provider = None
        oauth_sub_app = None

    async def _send_401(send: Send) -> None:
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"www-authenticate",
                 f'Bearer resource_metadata="{oauth_app.PRM_URL}"'.encode()),
                (b"content-type", b"text/plain; charset=utf-8"),
            ],
        })
        await send({"type": "http.response.body", "body": b"Unauthorized - OAuth bearer token required"})

    async def _send_404(send: Send) -> None:
        await send({
            "type": "http.response.start",
            "status": 404,
            "headers": [(b"content-type", b"text/plain; charset=utf-8")],
        })
        await send({"type": "http.response.body", "body": b"Not found"})

    async def _serve_mcp_noauth(scope: Scope, receive: Receive, send: Send) -> None:
        oauth_app.set_identity(None, "LAN (no-auth)")
        await session_manager.handle_request(scope, receive, send)

    async def _serve_mcp_auth(scope: Scope, receive: Receive, send: Send) -> None:
        headers = dict(scope.get("headers", []))
        auth_header = headers.get(b"authorization", b"").decode("utf-8", errors="replace")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
            at = await oauth_provider.load_access_token(token)
            if at is not None:
                oauth_app.set_identity(
                    oauth_provider.email_for_token(token),
                    oauth_provider.client_name(at.client_id),
                )
                await session_manager.handle_request(scope, receive, send)
                return
        await _send_401(send)

    async def _handle_lifespan(receive: Receive, send: Send) -> None:
        # Minimal ASGI lifespan: the session manager and cache warm-up are owned
        # by the serve loop below, not per-app, so both listeners share one
        # StreamableHTTPSessionManager and one warm-up.
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return

    def make_app(require_auth: bool):
        # /mcp is dispatched directly (no Starlette Mount) to avoid trailing-slash
        # redirects that break clients POSTing without one.
        async def app(scope: Scope, receive: Receive, send: Send):
            if scope["type"] == "lifespan":
                await _handle_lifespan(receive, send)
                return

            path = scope.get("path", "")
            if path == "/health":  # unauthenticated liveness check (shared MCP standard, section 5.3)
                await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"status": "ok"}'})
                return
            is_mcp = path in (oauth_app.MCP_PATH, oauth_app.MCP_PATH + "/")

            if not require_auth:
                if is_mcp:
                    await _serve_mcp_noauth(scope, receive, send)
                else:
                    await _send_404(send)
                return

            if is_mcp:
                await _serve_mcp_auth(scope, receive, send)
                return

            # /.well-known/*, /authorize, /oauth/google/callback, /token, /register, /revoke
            await oauth_sub_app(scope, receive, send)

        return app

    async with contextlib.AsyncExitStack() as stack:
        # One cache warm-up + one session manager for the whole process.
        warmup_task = asyncio.create_task(_client.warm_up_cache())
        stack.callback(warmup_task.cancel)
        stack.push_async_callback(_client.close)
        await stack.enter_async_context(session_manager.run())

        listeners = [(make_app(primary_auth), host, port)]
        if lan_host is not None and lan_port is not None:
            listeners.append((make_app(False), lan_host, lan_port))

        logger.info(
            "Starting MCP HTTP server: primary %s:%d (%s)%s",
            host, port,
            "OAuth" if primary_auth else "no-auth",
            f", LAN no-auth {lan_host}:{lan_port}" if lan_host and lan_port else "",
        )
        servers = [
            uvicorn.Server(uvicorn.Config(a, host=h, port=p, log_level="info"))
            for a, h, p in listeners
        ]
        await asyncio.gather(*(s.serve() for s in servers))


def run_server():
    """Synchronous entry point for the console script (`paprika-mcp`)."""
    global _client
    try:
        _apply_schema_inlining()
        config = get_config()
        _client = PaprikaClient(
            username=config.paprika_username, password=config.paprika_password
        )
        if _HTTP_MODE:
            # _serve_http owns the loop: both OAuth and the optional no-auth LAN
            # listener share one event loop, session manager and cache warm-up.
            asyncio.run(_serve_http())
        else:
            # FastMCP owns the stdio loop + lifespan (cache warm-up / client close).
            mcp.run()
    except Exception:
        # Non-zero exit + visible traceback in the journal for a misconfigured
        # environment, instead of silently "succeeding".
        logger.exception("Server startup failed")
        raise


if __name__ == "__main__":
    run_server()
