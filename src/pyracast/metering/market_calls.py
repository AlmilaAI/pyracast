from django.db import models


class MarketCall(models.TextChoices):
    SIGN_IN = "sign_in", "Sign-in"
    PLANT_LIST = "plant_list", "Plant list"
    UNITS_BY_PLANT = "units_by_plant", "Units by plant"
    UNITS_BY_ORG = "units_by_org", "Units by organization"
    ORGANIZATION_LIST = "organization_list", "Organization list"
    UNIT_CHECK = "unit_check", "Unit check"
    PLAN = "plan", "Plan"
    REALTIME_DIRECTORY = "realtime_directory", "Realtime directory"
    SETTLEMENT_DIRECTORY = "settlement_directory", "Settlement directory"
    REALTIME_GENERATION = "realtime_generation", "Realtime generation"
    SETTLEMENT_INJECTION = "settlement_injection", "Settlement injection"
