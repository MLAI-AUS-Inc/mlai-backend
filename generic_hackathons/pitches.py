"""Live pitch running order: teams shuffled across parallel Zoom rooms."""
import datetime
import secrets


def build_schedule(teams, rooms, start_at, minutes, rng=None):
    """Shuffle teams and deal them round-robin across rooms.

    Returns (team, room, pitch_at, order) for every team. Rooms run in
    parallel, so slot k in every room starts at start_at + k * minutes.
    """
    if not rooms:
        raise ValueError("Add at least one room first.")
    shuffled = list(teams)
    (rng or secrets.SystemRandom()).shuffle(shuffled)
    slot_length = datetime.timedelta(minutes=minutes)
    schedule = []
    for index, team in enumerate(shuffled):
        slot = index // len(rooms)
        schedule.append((team, rooms[index % len(rooms)], start_at + slot * slot_length, slot + 1))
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
