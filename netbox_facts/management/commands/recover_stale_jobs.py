"""Management command to recover collection plans stuck in WORKING or QUEUED state."""

import logging

import django_rq
from django.core.management.base import BaseCommand
from netbox.constants import RQ_QUEUE_DEFAULT
from rq.exceptions import NoSuchJobError
from rq.job import Job as RQJob
from rq.job import JobStatus

from netbox_facts.choices import CollectorStatusChoices
from netbox_facts.models import CollectionPlan

logger = logging.getLogger(__name__)

#: Queue states a job does not come back from.
ENDED_RQ_STATUSES = (JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED)


def is_abandoned(job):
    """Return True when the queue will never carry this unfinished job on.

    NetBox closes a job's row from inside the worker, so a killed worker or
    a flushed queue leaves the row pending or running for good. Only the
    queue can tell such a row from a job that is genuinely underway. The
    job is looked up by ID rather than through its queue, because the
    plan's priority, and with it the queue, may have changed since.
    """
    try:
        rq_job = RQJob.fetch(str(job.job_id), connection=django_rq.get_connection(RQ_QUEUE_DEFAULT))
    except NoSuchJobError:
        return True
    return rq_job.get_status() in ENDED_RQ_STATUSES


class Command(BaseCommand):
    help = "Recover collection plans stuck in WORKING or QUEUED state with no active job."

    def handle(self, *args, **options):
        stale_plans = CollectionPlan.objects.filter(
            status__in=(
                CollectorStatusChoices.WORKING,
                CollectorStatusChoices.QUEUED,
            )
        )

        recovered = 0
        for plan in stale_plans:
            job = plan.get_current_job()
            if job is None or is_abandoned(job):
                CollectionPlan.objects.filter(pk=plan.pk).update(
                    status=CollectorStatusChoices.STALLED,
                )
                recovered += 1
                self.stdout.write(self.style.WARNING(f"Recovered stale plan '{plan.name}' (pk={plan.pk})"))

        if recovered:
            self.stdout.write(self.style.SUCCESS(f"Recovered {recovered} stale plan(s)."))
        else:
            self.stdout.write("No stale plans found.")
