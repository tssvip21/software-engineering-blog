from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from care.trial import template


class Command(BaseCommand):
    help = "체험용 가상 데이터 원본을 만들어 고정 자료로 저장합니다. 데이터베이스에는 남기지 않습니다."

    def handle(self, *args, **options):
        # The build writes and rolls back rows; keep it away from shared databases.
        if settings.ON_VERCEL or not settings.DEBUG:
            raise CommandError("로컬 개발 환경에서만 실행할 수 있습니다.")
        data = template.build()
        template.write(data)
        summary = ", ".join(f"{name.split('.')[-1]} {count}" for name, count in template.counts(data).items())
        self.stdout.write(f"{template.FIXTURE.name}: {data['base_day']} · {summary}")
