"""Compatibility command; actual guarded authoring belongs to shared training."""
from training.management.commands.seed_training_pilot import Command as SharedCommand

class Command(SharedCommand):
    def handle(self,*args,**options):
        options["programme"]="volunteer"
        return super().handle(*args,**options)
