import csv
import re
import secrets
import string
from pathlib import Path

from rich import print
from rich.prompt import Confirm, IntPrompt, Prompt
from sqlalchemy import select

from ..core.db.database_sync import get_db_ctx, init_db
from ..core.security import get_password_hash
from ..models import Tier, User
from ..schemas.user import UserCreate, UserCreateInternal, UserRole


def audit_admin_users():
    """List the app users allowed into the admin interface (role=admin)."""
    init_db()
    with get_db_ctx() as session:
        admins = (
            session.execute(
                select(User).where(User.role == UserRole.admin).order_by(User.id)
            )
            .scalars()
            .all()
        )
        print("Admin Users Audit:")
        print("-" * 50)
        if not admins:
            print("[yellow]No users with role 'admin'. Use create-admin.[/]")
        for user in admins:
            # Login also requires the account to be verified and not deleted
            can_login = user.is_verified and not user.is_deleted
            print(f"Username: {user.username}")
            print(f"Email: {user.email}")
            print(f"Can log in: {'yes' if can_login else 'no'}")
            print("-" * 30)


def _add_user(session, user_create: UserCreate, role: UserRole) -> User | None:
    """Add a verified user with ``role`` (UserCreate always forces role=user).
    Returns None, adding nothing, if the username or email is already taken."""
    taken = session.execute(
        select(User.id).where(
            (User.username == user_create.username) | (User.email == user_create.email)
        )
    ).first()
    if taken:
        return None
    user_internal = UserCreateInternal(
        **user_create.model_dump(exclude={"password", "role", "is_verified"}),
        hashed_password=get_password_hash(user_create.password),
        role=role,
        is_verified=True,
    )
    user = User(**user_internal.model_dump())
    session.add(user)
    session.flush()
    return user


def create_admin_user():
    """
    Give a user admin access (role=admin): promotes an existing app user, or
    creates a new one. Admins log into the admin interface with their app
    username/email and password.
    """
    username = Prompt.ask("Enter the username", default="admin")
    init_db()

    with get_db_ctx() as session:
        user = session.execute(
            select(User).where(User.username == username)
        ).scalar_one_or_none()
        if user is not None:
            if not Confirm.ask(
                f"User '{username}' exists with role '{user.role.value}'. "
                "Promote to admin?"
            ):
                return username, None
            user.role = UserRole.admin
            user.is_verified = True
            return username, True

    name = Prompt.ask("Enter the name", default=username)
    email = Prompt.ask("Enter the email")
    passwd = Prompt.ask("Enter the password", password=True)
    passwd_ = Prompt.ask("Confirm the password", password=True)

    if passwd != passwd_:
        print("[red]Passwords do not match. Please try again.[/]")
        return (username, None)

    try:
        user_create = UserCreate(
            name=name, username=username, email=email, password=passwd
        )
    except Exception as e:
        print(f"[red]Validation error: {e}[/]")
        return (username, None)

    with get_db_ctx() as session:
        if _add_user(session, user_create, UserRole.admin) is None:
            print(f"[red]Username '{username}' or email '{email}' already exists.[/]")
            return (username, None)

    return username, True


def create_user():
    """Create a user with a selectable role via CLI."""
    name = Prompt.ask("Enter the name")
    username = Prompt.ask("Enter the username", default="user")
    email = Prompt.ask("Enter the email", default="user@ejemplo.com")
    institution = Prompt.ask("Enter the name of the institution", default="")
    description = Prompt.ask("Enter a brief description", default="")

    # Role selection
    print("\n[bold]Select user role:[/]")
    roles = list(UserRole)
    for idx, role in enumerate(roles, 1):
        print(f"  [cyan]{idx}[/]. {role.value}")

    role_choice = IntPrompt.ask(
        "Enter your choice",
        choices=[str(i) for i in range(1, len(roles) + 1)],
        default=1,
    )
    selected_role = roles[role_choice - 1]

    passwd = Prompt.ask("Enter the password", password=True)
    passwd_ = Prompt.ask("Confirm the password", password=True)

    if passwd != passwd_:
        print("[red]Passwords do not match. Please try again.[/]")
        return (username, None)

    try:
        user_create = UserCreate(
            name=name,
            username=username,
            email=email,
            institution=institution or None,
            description=description or None,
            password=passwd,
        )
    except Exception as e:
        print(f"[red]Validation error: {e}[/]")
        return (username, None)

    init_db()
    with get_db_ctx() as session:
        if _add_user(session, user_create, selected_role) is None:
            print(f"[red]Username '{username}' or email '{email}' already exists.[/]")
            return (username, None)

    return username, selected_role.value


_PASSWORD_SPECIALS = "!@#$%^&*()-_=+"


def generate_password(length: int = 8) -> str:
    """Return a random password that satisfies the ``UserCreate`` strength
    rules (>= 8 chars including a lowercase letter, an uppercase letter, a
    digit and a special character)."""
    length = max(length, 8)
    alphabet = string.ascii_letters + string.digits + _PASSWORD_SPECIALS
    chars = [
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.digits),
        secrets.choice(_PASSWORD_SPECIALS),
    ]
    chars += [secrets.choice(alphabet) for _ in range(length - 4)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def create_batch_users(prefix: str, count: int, output: Path):
    """Create ``count`` anonymous users ``<prefix>1`` .. ``<prefix><count>``.

    Every user gets name ``"Anonimo"``, email ``<username>@anonimo.com``, no
    institution or description, role ``user`` and a random strong password.
    Existing usernames/emails are left untouched. Each created username and
    its plaintext password are written to ``output`` as CSV so they can be
    distributed.

    Returns ``(created_count, skipped_count, output_path)``.

    Raises
    ------
    ValueError
        If the prefix is empty/invalid, the count is < 1, or the resulting
        usernames would exceed the 20-character limit.
    """
    prefix = prefix.strip()
    if not re.fullmatch(r"[a-z0-9]+", prefix):
        raise ValueError(
            "Prefix must be non-empty and contain only lowercase letters and digits."
        )
    if count < 1:
        raise ValueError("Count must be >= 1.")

    longest_username = len(prefix) + len(str(count))
    if longest_username > 20:
        raise ValueError(
            f"Username '{prefix}{count}' would exceed the 20-character limit; "
            "use a shorter prefix or a smaller count."
        )

    init_db()

    created: list[tuple[str, str, str]] = []
    skipped: list[str] = []
    output = Path(output)

    with get_db_ctx() as session:
        for n in range(1, count + 1):
            username = f"{prefix}{n}"
            email = f"{username}@anonimo.com"
            password = generate_password()
            user_create = UserCreate(
                name="Anonimo",
                username=username,
                email=email,
                institution=None,
                description=None,
                password=password,
                role=UserRole.user,
            )
            if _add_user(session, user_create, UserRole.user) is None:
                skipped.append(username)
                continue
            created.append((username, email, password))

        # Written before the commit: if this fails, no user is created whose
        # password would be lost (only its hash is stored).
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["username", "email", "name", "password"])
            for username, email, password in created:
                writer.writerow([username, email, "Anonimo", password])

    return len(created), len(skipped), output


def create_tier():
    tiername = Prompt.ask("Enter the tier name", default="free")
    init_db()  # Ensure tables are created before querying

    with get_db_ctx() as session:
        query = select(Tier).where(Tier.name == tiername)
        result = session.execute(query)
        tier = result.scalar_one_or_none()

    if tier is not None:
        print(f"[red]Tier name '{tiername}' already exists[/]")
        return False

    with get_db_ctx() as session:
        session.add(Tier(name=tiername))

    print(f"Tiername '{tiername}' created successfully.")
