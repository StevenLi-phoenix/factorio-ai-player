"""
Factorio MCP server — READ-ONLY.

A deliberately powerless sibling of mcp_server.py. It exposes the same RCON
connection but refuses to change the game: no building, no mining, no skills,
no research, no `game.speed`, and no killing biters. Use it to inspect, debug
and measure a running factory when you do NOT want the agent able to alter it.

Why a separate server instead of a flag: read-only has to be structural. A flag
on the read-write server is one forgotten branch away from a mutation, and the
whole point here is that an operator can attach an agent to a live game and know
it cannot touch anything.

Two layers of enforcement:

1. Tool surface — every tool below only reads. There is no place/mine/craft/
   research tool, and no wrapper around the mod's `run_skill` remote.

2. Lua guard — `query_lua` runs arbitrary Lua, so it is filtered. Any snippet
   containing a mutating API name, an assignment to a game property, or a
   `remote.call` is rejected before it reaches RCON. This is a guardrail against
   an agent (or a careless operator) reaching for a mutation, not a security
   boundary: Lua is too dynamic to sandbox by pattern matching, and anyone with
   the RCON password can bypass it anyway.

Run it:
    pip install "mcp[cli]<2"          # 2.x renamed mcp.server.fastmcp
    python -m bridge.factorio.mcp_readonly

Connection settings come from bridge/.env, same as the bridge and the
read-write MCP server.
"""

import logging
import re
import threading

from ..config import ConfigLoader
from .rcon import RCONGateway

try:
    from mcp.server.fastmcp import FastMCP
except ImportError as e:  # pragma: no cover - import-time guard
    raise SystemExit(
        'mcp is not installed, or version 2.x is installed. Run:  pip install "mcp[cli]<2"\n'
        f"(original error: {e})"
    )

log = logging.getLogger(__name__)

_cfg = ConfigLoader().get()
_GW = RCONGateway(_cfg.rcon.host, _cfg.rcon.port, _cfg.rcon.password)
_LOCK = threading.Lock()

mcp = FastMCP("factorio-readonly")


# ---------------------------------------------------------------------------
# Lua write-guard
# ---------------------------------------------------------------------------

# Method calls and globals that change the world. Matched as whole words so
# `entity.destroy()` is caught but a variable named `destroyed_count` is not.
_BANNED_CALLS = [
    # entity lifecycle
    "create_entity", "destroy", "die", "revive", "clone", "clear",
    "order_deconstruction", "cancel_deconstruction", "order_upgrade",
    # inventory / items
    "insert", "remove_item", "insert_at_back", "insert_at", "set_stack",
    "clear_items_inside", "remove_items",
    # character actions
    "begin_crafting", "cancel_crafting", "mine_entity", "teleport", "shoot",
    "build_from_cursor", "update_selected_entity",
    # machine configuration
    "set_recipe", "set_filter", "set_inventory_filter", "set_request_slot",
    "rotate", "damage",
    # force / research
    "add_research", "cancel_current_research", "reset_technology_effects",
    "enable_all_recipes", "enable_all_technologies", "research_all_technologies",
    "chart_all", "set_evolution_factor", "kill_all_units",
    # surface / tiles
    "set_tiles", "create_decoratives", "destroy_decoratives", "delete_chunk",
    "regenerate_entity", "set_multi_command",
    # anything that reaches into the mod, which can do all of the above
    "remote.call",
]

# Only a word boundary, NOT `(?<![\w.])`: a method call is always preceded by a
# dot (`entity.destroy()`), so excluding `.` in the lookbehind would let every
# mutating call through — which is exactly what it did the first time.
_BANNED_CALL_RE = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(c) for c in _BANNED_CALLS) + r")(?!\w)"
)

# A property assignment: something ending in `.field` or `[expr]` on the left of
# a single `=`. Assigning to a bare local (`local n = 0`) is harmless; assigning
# to a property (`entity.direction = 8`) is a mutation.
_PROP_ASSIGN_RE = re.compile(r"(?:[\w\)\]]\s*\.\s*\w+|\])\s*=(?!=)")


def _strip_literals(src: str) -> str:
    """Blank out string literals and comments so the scanners below only ever
    look at code. Without this, an item name like 'set_recipe' inside a filter
    would read as a call, and an `=` inside a string would read as assignment."""
    out, i, n = [], 0, len(src)
    while i < n:
        if src.startswith("--", i):                       # line comment
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        if src.startswith("[[", i):                       # long string
            j = src.find("]]", i + 2)
            out.append(" ")
            i = n if j < 0 else j + 2
            continue
        c = src[i]
        if c in "\"'":                                    # quoted string
            i += 1
            while i < n and src[i] != c:
                i += 2 if src[i] == "\\" else 1
            out.append(" ")
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _property_assignment(code: str) -> str | None:
    """Find an assignment to a property outside any table constructor.

    Brace depth is what separates the two meanings of `=` in Lua: inside `{...}`
    it names a table field (`find_entities_filtered{name='x'}` — a read), at
    depth 0 it assigns (`e.direction = 8` — a write).
    """
    depth, start = 0, 0
    for i, c in enumerate(code):
        if c == "{":
            if depth == 0:
                hit = _PROP_ASSIGN_RE.search(code, start, i)
                if hit:
                    return hit.group(0).strip()
            depth += 1
        elif c == "}":
            depth = max(0, depth - 1)
            if depth == 0:
                start = i + 1
    if depth == 0:
        hit = _PROP_ASSIGN_RE.search(code, start)
        if hit:
            return hit.group(0).strip()
    return None


def _reject_reason(lua: str) -> str | None:
    """Return why `lua` is not read-only, or None if it looks safe."""
    code = _strip_literals(lua)
    hit = _BANNED_CALL_RE.search(code)
    if hit:
        return f"'{hit.group(0)}' mutates game state"
    assigned = _property_assignment(code)
    if assigned:
        return f"assignment to a game property ('{assigned}')"
    return None


def _q(lua: str) -> str:
    """Run a read-only Lua snippet and return its rcon.print output."""
    with _LOCK:
        result = _GW.query_lua(lua)
    if result is None:
        return "ERROR: RCON send failed (is Factorio running with RCON enabled?)"
    return result.strip()


# ---------------------------------------------------------------------------
# Shared Lua fragments
# ---------------------------------------------------------------------------

# Reverse map of defines.entity_status so statuses print as names, not integers.
_STATUS_MAP = "local rev={} for k,v in pairs(defines.entity_status) do rev[v]=k end "

# Belt lane contents, the single most useful thing when a line has stalled:
# it distinguishes "empty" from "full of the wrong item" from "two items
# fighting over one lane".
_LANES = (
    "local function lanes(e) local t={} "
    "for k=1,e.get_max_transport_line_index() do local p={} "
    "for _,it in ipairs(e.get_transport_line(k).get_contents()) do "
    "p[#p+1]=it.name..'x'..it.count end "
    "t[#t+1]='L'..k..'['..table.concat(p,'|')..']' end "
    "return table.concat(t,' ') end "
)


@mcp.tool()
def query_lua(code: str) -> str:
    """Run READ-ONLY Lua and return its output. Must call rcon.print(...).

    Mutating calls (create_entity, destroy, insert, teleport, set_recipe,
    add_research, remote.call, ...) and assignments to game state are rejected
    before they reach the game. Use this for ad-hoc inspection the specific
    tools below do not cover.
    """
    reason = _reject_reason(code)
    if reason:
        return (
            f"REJECTED (read-only server): {reason}.\n"
            "This MCP cannot change the game. Use the read-write factorio server "
            "if a mutation is genuinely intended."
        )
    return _q(code)


# ---------------------------------------------------------------------------
# Situation
# ---------------------------------------------------------------------------

@mcp.tool()
def get_tick() -> str:
    """Current tick, elapsed in-game time, and the game speed multiplier."""
    return _q(
        "rcon.print(string.format('tick %d  |  %.1f min in-game  |  speed x%.2f (%d tps)',"
        "game.tick, game.tick/3600, game.speed, math.floor(game.speed*60)))"
    )


@mcp.tool()
def get_factory_state() -> str:
    """The mod's own situation snapshot: character, inventory, factory roster,
    research, power, ghost/deconstruction counts, autonomy flag (JSON)."""
    return _q(
        "local ok,r=pcall(function() return remote.call('ai_player','get_state') end) "
        "rcon.print(ok and helpers.table_to_json(r) or ('ERROR: '..tostring(r)))"
    )


@mcp.tool()
def production_rates(items: str = "") -> str:
    """Items produced per minute, the headline number for any throughput goal.

    items: comma-separated item names. Empty = a sensible early-game set
    (plates, gears, circuits, belts, inserters, both science packs).
    """
    default = ("iron-plate,copper-plate,iron-gear-wheel,electronic-circuit,"
               "copper-cable,transport-belt,inserter,coal,iron-ore,copper-ore,"
               "automation-science-pack,logistic-science-pack")
    names = [n.strip() for n in (items or default).split(",") if n.strip()]
    lua_list = ",".join(f"'{n}'" for n in names)
    return _q(
        "local f=game.forces.player local s=game.surfaces.nauvis "
        "local st=f.get_item_production_statistics(s) local out={} "
        f"for _,n in ipairs({{{lua_list}}}) do "
        "local ok,v=pcall(function() return st.get_flow_count{name=n,category='input',"
        "precision_index=defines.flow_precision_index.one_minute} end) "
        "if ok and v and v>0 then out[#out+1]=string.format('%-26s %6.1f/min',n,v) end end "
        "rcon.print(#out>0 and table.concat(out,'\\n') or 'nothing produced in the last minute')"
    )


@mcp.tool()
def entity_status(name: str, area: str = "") -> str:
    """Tally entities of `name` by status — the fastest way to find a stall.

    name: prototype name, e.g. 'stone-furnace', 'assembling-machine-1'.
    area: optional 'x1,y1,x2,y2' bounding box; empty = whole surface.
    Statuses like no_power / no_ingredients / full_output / waiting_for_source_items
    each point at a different upstream problem.
    """
    filt = f"name='{name}'"
    if area.strip():
        try:
            x1, y1, x2, y2 = (float(v) for v in area.split(","))
            filt += f",area={{{{{x1},{y1}}},{{{x2},{y2}}}}}"
        except ValueError:
            return "ERROR: area must be 'x1,y1,x2,y2'"
    return _q(
        _STATUS_MAP +
        f"local c={{}} local n=0 for _,e in ipairs(game.surfaces.nauvis.find_entities_filtered{{{filt}}}) do "
        "local k=rev[e.status] or tostring(e.status) c[k]=(c[k] or 0)+1 n=n+1 end "
        "local out={} for k,v in pairs(c) do out[#out+1]=string.format('%-34s %d',k,v) end "
        "table.sort(out) "
        f"rcon.print(n==0 and 'no {name} found' or (('total %d\\n'):format(n)..table.concat(out,'\\n')))"
    )


# ---------------------------------------------------------------------------
# Belts — where throughput problems actually live
# ---------------------------------------------------------------------------

@mcp.tool()
def belt_at(x: float, y: float) -> str:
    """Direction and per-lane contents of the belt at (x, y).

    Lane detail matters: a line can be 'full' yet starve its consumers because
    both ingredients landed on the same lane.
    """
    return _q(
        _LANES +
        f"local e=game.surfaces.nauvis.find_entities_filtered{{position={{x={x},y={y}}},radius=0.35}}[1] "
        "if not e then rcon.print('nothing there') return end "
        "if e.type~='transport-belt' and e.type~='underground-belt' and e.type~='splitter' then "
        "rcon.print(e.name..' (not a belt)') return end "
        "rcon.print(string.format('%s dir=%d  %s',e.name,e.direction,lanes(e)))"
    )


@mcp.tool()
def belt_line(y: float, x_from: float, x_to: float, horizontal: bool = True) -> str:
    """Walk a belt row/column and report gaps, direction flips and lane contents.

    Scans y=`y` from x_from..x_to (horizontal=True), or x=`y` from y_from..y_to
    (horizontal=False). Gaps and unexpected directions are the two failure modes
    that silently cut a line in half — usually a power pole dropped onto the row.
    """
    axis = ("x", "y") if horizontal else ("y", "x")
    pos = f"{{x=i,y={y}}}" if horizontal else f"{{x={y},y=i}}"
    return _q(
        _LANES +
        f"local out={{}} local gaps=0 "
        f"for i={x_from},{x_to},({x_to}>={x_from}) and 1 or -1 do "
        f"local e=game.surfaces.nauvis.find_entities_filtered{{position={pos},radius=0.35}}[1] "
        "if not e then out[#out+1]=string.format('%7.1f  GAP (empty)',i) gaps=gaps+1 "
        "elseif e.type=='transport-belt' or e.type=='underground-belt' or e.type=='splitter' then "
        "local c=lanes(e) if c:find('%[%]%s*L?%d?%[?%]?$') or c:find('^L1%[%] L2%[%]$') then c='(empty)' end "
        "out[#out+1]=string.format('%7.1f  %s dir=%d %s',i,e.name,e.direction,c) "
        "else out[#out+1]=string.format('%7.1f  BLOCKED by %s',i,e.name) gaps=gaps+1 end end "
        f"rcon.print(('scanning {axis[0]} along {axis[1]}={y}, %d obstruction(s)\\n'):format(gaps)"
        "..table.concat(out,'\\n'))"
    )


@mcp.tool()
def inserter_at(x: float, y: float) -> str:
    """Pickup and drop coordinates of the inserter at (x, y), plus what is there.

    Inserter `direction` is counter-intuitive: it names the side the inserter
    PICKS UP from, and it drops on the opposite side. Reading the resolved
    positions is the only reliable way to confirm an inserter is wired the way
    you think.
    """
    return _q(
        _STATUS_MAP +
        f"local e=game.surfaces.nauvis.find_entities_filtered{{position={{x={x},y={y}}},radius=0.35,type='inserter'}}[1] "
        "if not e then rcon.print('no inserter there') return end "
        "local function what(p) local t={} "
        "for _,z in ipairs(game.surfaces.nauvis.find_entities_filtered{position=p,radius=0.35}) do "
        "if z.type~='resource' then t[#t+1]=z.name end end "
        "return #t>0 and table.concat(t,'+') or 'nothing' end "
        "rcon.print(string.format('%s dir=%d status=%s\\n  pickup (%.1f,%.1f) -> %s\\n  drop   (%.1f,%.1f) -> %s',"
        "e.name,e.direction,rev[e.status],e.pickup_position.x,e.pickup_position.y,what(e.pickup_position),"
        "e.drop_position.x,e.drop_position.y,what(e.drop_position)))"
    )


# ---------------------------------------------------------------------------
# Power
# ---------------------------------------------------------------------------

@mcp.tool()
def power_report() -> str:
    """Generation vs capacity, and every electric-pole network on the surface.

    More than one network means something is islanded — the usual cause of a
    block that is built correctly but sits at no_power.
    """
    return _q(
        _STATUS_MAP +
        "local s=game.surfaces.nauvis local gen,cap=0,0 "
        "for _,e in ipairs(s.find_entities_filtered{type='generator'}) do "
        "gen=gen+e.energy_generated_last_tick*60 "
        "cap=cap+e.prototype.get_max_energy_production(e.quality)*60 end "
        "local nets={} "
        "for _,p in ipairs(s.find_entities_filtered{type='electric-pole'}) do "
        "local n=p.electric_network_id or 0 "
        "nets[n]=nets[n] or {c=0,x1=1e9,x2=-1e9,y1=1e9,y2=-1e9} local t=nets[n] t.c=t.c+1 "
        "t.x1=math.min(t.x1,p.position.x) t.x2=math.max(t.x2,p.position.x) "
        "t.y1=math.min(t.y1,p.position.y) t.y2=math.max(t.y2,p.position.y) end "
        "local out={string.format('generation %.2f MW / capacity %.2f MW',gen/1e6,cap/1e6),'networks:'} "
        "for id,t in pairs(nets) do out[#out+1]=string.format("
        "'  net %-6s %4d poles  x %.0f..%.0f  y %.0f..%.0f',tostring(id),t.c,t.x1,t.x2,t.y1,t.y2) end "
        "local un=0 "
        "for _,e in ipairs(s.find_entities_filtered{force='player'}) do "
        "if e.status==defines.entity_status.no_power "
        "or e.status==defines.entity_status.not_plugged_in_electric_network then un=un+1 end end "
        "out[#out+1]=string.format('unpowered entities: %d',un) "
        "rcon.print(table.concat(out,'\\n'))"
    )


@mcp.tool()
def unpowered(limit: int = 30) -> str:
    """List entities that have no power or are not connected to any network."""
    return _q(
        _STATUS_MAP +
        "local out={} "
        "for _,e in ipairs(game.surfaces.nauvis.find_entities_filtered{force='player'}) do "
        "if e.status==defines.entity_status.no_power "
        "or e.status==defines.entity_status.not_plugged_in_electric_network then "
        "out[#out+1]=string.format('%-28s (%.1f,%.1f) %s',e.name,e.position.x,e.position.y,rev[e.status]) end end "
        f"local n=#out for i=#out,{limit}+1,-1 do out[i]=nil end "
        "rcon.print(n==0 and 'everything is powered' or (('%d unpowered:\\n'):format(n)..table.concat(out,'\\n')))"
    )


# ---------------------------------------------------------------------------
# Research and resources
# ---------------------------------------------------------------------------

@mcp.tool()
def research_status() -> str:
    """Current research plus every trigger technology still pending.

    Trigger techs complete by doing (craft/mine/build), not by queuing, and the
    mod credits the AI's hand-crafting itself — see scripts/triggers.lua.
    """
    return _q(
        "local f=game.forces.player local out={} "
        "local cur=f.current_research "
        "out[#out+1]=cur and string.format('researching %s  %.0f%%  (%d units x %.0fs)',"
        "cur.name,(f.research_progress or 0)*100,cur.research_unit_count,cur.research_unit_energy/60) "
        "or 'no research in progress' "
        "local ok,r=pcall(function() return remote.call('ai_player','trigger_status') end) "
        "if ok and r then out[#out+1]='' out[#out+1]='pending trigger techs:' "
        "for _,p in ipairs(r.pending) do out[#out+1]='  '..p.tech..' -- '..p.need end "
        "if #r.pending==0 then out[#out+1]='  (none)' end "
        "out[#out+1]='' out[#out+1]='AI hand-craft ledger (invisible to production stats):' "
        "local any=false for k,v in pairs(r.hand_crafted) do any=true out[#out+1]=string.format('  %-24s %d',k,v) end "
        "if not any then out[#out+1]='  (empty)' end end "
        "local n=0 for _,t in pairs(f.technologies) do if not t.researched and t.enabled then "
        "local m=true for _,p in pairs(t.prerequisites) do if not p.researched then m=false end end "
        "if m then n=n+1 end end end "
        "out[#out+1]='' out[#out+1]=string.format('researchable right now: %d',n) "
        "rcon.print(table.concat(out,'\\n'))"
    )


@mcp.tool()
def resource_survey(radius: int = 200) -> str:
    """Ore patches within `radius` of origin, bucketed 64x64, richest first.

    Use before choosing a build site: patch positions decide belt lengths, and
    belt length is most of the build cost.
    """
    return _q(
        f"local s=game.surfaces.nauvis local R={radius} local out={{}} "
        "for _,res in ipairs({'iron-ore','copper-ore','coal','stone','uranium-ore','crude-oil'}) do "
        "local b={} "
        "for _,e in ipairs(s.find_entities_filtered{area={{-R,-R},{R,R}},name=res}) do "
        "local k=math.floor(e.position.x/64)*64 ..','.. math.floor(e.position.y/64)*64 "
        "b[k]=b[k] or {n=0,a=0,x=math.floor(e.position.x/64)*64+32,y=math.floor(e.position.y/64)*64+32} "
        "b[k].n=b[k].n+1 b[k].a=b[k].a+e.amount end "
        "local l={} for _,v in pairs(b) do if v.n>=20 then l[#l+1]=v end end "
        "table.sort(l,function(p,q) return p.a>q.a end) "
        "for i=1,math.min(3,#l) do out[#out+1]=string.format('%-12s (%5d,%5d)  %4d tiles  %9d total',"
        "res,l[i].x,l[i].y,l[i].n,l[i].a) end end "
        "rcon.print(#out>0 and table.concat(out,'\\n') or 'no charted resources in range')"
    )


@mcp.tool()
def count_entities(name: str = "") -> str:
    """Census of player-force entities, or the count of one prototype."""
    if name.strip():
        return _q(
            f"rcon.print(game.surfaces.nauvis.count_entities_filtered"
            f"{{name='{name}',force='player'}}..' x {name}')"
        )
    return _q(
        "local c={} "
        "for _,e in ipairs(game.surfaces.nauvis.find_entities_filtered{force='player'}) do "
        "c[e.name]=(c[e.name] or 0)+1 end "
        "local l={} for k,v in pairs(c) do l[#l+1]={k,v} end "
        "table.sort(l,function(a,b) return a[2]>b[2] end) "
        "local out={} for i=1,math.min(25,#l) do out[#out+1]=string.format('%-30s %5d',l[i][1],l[i][2]) end "
        "rcon.print(table.concat(out,'\\n'))"
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if _GW.connect():
        log.info("RCON connected to %s:%d (READ-ONLY)", _cfg.rcon.host, _cfg.rcon.port)
    else:
        log.warning("RCON not reachable at %s:%d yet — tools retry on first call",
                    _cfg.rcon.host, _cfg.rcon.port)
    mcp.run()  # stdio transport


if __name__ == "__main__":
    main()
