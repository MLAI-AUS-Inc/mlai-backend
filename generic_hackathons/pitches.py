"""Live pitch running order: teams shuffled across parallel Zoom rooms."""
import datetime
import secrets
from collections import Counter

LOCATION_LABELS = {'sydney': 'Sydney', 'melbourne': 'Melbourne', 'virtual': 'Virtual'}
FALLBACK_LOCATION = 'virtual'


def team_location(member_locations):
    """Where most of a team is. Ties, and teams where nobody has answered, are Virtual."""
    counts = Counter(location for location in member_locations if location in LOCATION_LABELS)
    if not counts:
        return FALLBACK_LOCATION
    ranked = counts.most_common()
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return FALLBACK_LOCATION
    return ranked[0][0]


def build_preferred_schedule(teams, rooms, start_at, minutes, location_of_team, location_of_room, rng=None):
    """Best effort: each team pitches in a room for its own location, rooms stay even.

    No room takes more than ceil(teams / rooms) teams. A team whose location
    has no room, or whose location's rooms are full, goes to the least-busy
    room overall. Returns (team, room, pitch_at, order) like build_schedule.
    """
    if not rooms:
        raise ValueError("Add at least one room first.")
    shuffled = list(teams)
    (rng or secrets.SystemRandom()).shuffle(shuffled)
    cap = -(-len(shuffled) // len(rooms)) if shuffled else 0
    load = {id(room): 0 for room in rooms}
    position = {id(room): index for index, room in enumerate(rooms)}
    slot_length = datetime.timedelta(minutes=minutes)
    schedule = []

    def place(team, room):
        slot = load[id(room)]
        load[id(room)] += 1
        schedule.append((team, room, start_at + slot * slot_length, slot + 1))

    overflow = []
    for team in shuffled:
        location = location_of_team(team)
        own = [room for room in rooms if location_of_room(room) == location and load[id(room)] < cap]
        if own:
            place(team, min(own, key=lambda r: (load[id(r)], position[id(r)])))
        else:
            overflow.append(team)
    for team in overflow:
        place(team, min(rooms, key=lambda r: (load[id(r)], position[id(r)])))
    return schedule


def build_schedule(teams, rooms, start_at, minutes, rng=None, location_of_team=None, location_of_room=None):
    """Shuffle teams and deal each into the least-busy room for its location.

    Without location functions every room takes every team. With them, a
    team only goes to rooms for its own location; a location with teams but
    no room is an error. Rooms run in parallel, so a room's k-th team starts
    at start_at + k * minutes. Returns (team, room, pitch_at, order).
    """
    if not rooms:
        raise ValueError("Add at least one room first.")
    location_of_team = location_of_team or (lambda team: None)
    location_of_room = location_of_room or (lambda room: None)
    shuffled = list(teams)
    (rng or secrets.SystemRandom()).shuffle(shuffled)

    pools = {}
    for team in shuffled:
        location = location_of_team(team)
        if location not in pools:
            pools[location] = [room for room in rooms if location_of_room(room) == location]
    missing = sorted(LOCATION_LABELS.get(location, location or 'some') for location, pool in pools.items() if not pool)
    if missing:
        names = " and ".join(missing)
        raise ValueError(f"There's no room for {names} teams yet. Add a room for each, then shuffle again.")

    load = {id(room): 0 for room in rooms}
    position = {id(room): index for index, room in enumerate(rooms)}
    slot_length = datetime.timedelta(minutes=minutes)
    schedule = []
    for team in shuffled:
        pool = pools[location_of_team(team)]
        room = min(pool, key=lambda r: (load[id(r)], position[id(r)]))
        slot = load[id(room)]
        load[id(room)] += 1
        schedule.append((team, room, start_at + slot * slot_length, slot + 1))
    return schedule


def renumber_room(room):
    """Order a room's teams by pitch time (unscheduled last), numbering from 1."""
    teams = sorted(
        room.teams.all(),
        key=lambda team: (team.pitch_at is None, team.pitch_at or datetime.datetime.max, team.id),
    )
    for position, team in enumerate(teams, start=1):
        if team.pitch_order != position:
            team.pitch_order = position
            team.save(update_fields=['pitch_order'])
