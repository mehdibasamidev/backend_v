from django.core.management.base import BaseCommand, CommandError

from apps.chat.support_transfer import transfer_support_account


class Command(BaseCommand):
    help = "Transfer a retired support account's chats and VPN orders to the active admin."

    def add_arguments(self, parser):
        parser.add_argument("--source-id", required=True)
        parser.add_argument("--target-id", required=True)
        parser.add_argument("--username", required=True)

    def handle(self, *args, **options):
        try:
            result = transfer_support_account(
                source_id=options["source_id"], target_id=options["target_id"],
                username=options["username"],
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(
            f"Support transfer complete: {result['rooms']} rooms, "
            f"{result['messages']} messages, {result['subscriptions']} VPN orders."
        ))
