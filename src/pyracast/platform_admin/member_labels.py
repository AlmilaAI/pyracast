from django.contrib.auth.models import User


def member_label(user: User) -> str:
    return user.email or user.get_username()
