"""Render and send emails using authorized resources associated with an outbox event."""

from email.utils import make_msgid
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

from .models import Application, FeedbackReport, Interview, ScoreRevision
from .notification_contract import EVENT_MESSAGES


@lru_cache(maxsize=1)
def logo_bytes():
    return (Path(settings.BASE_DIR) / 'templates' / 'emails' / 'skillsense-mark.png').read_bytes()


class WorkflowEmail(EmailMultiAlternatives):
    def __init__(self, row, subject, body, html, logo_id):
        super().__init__(subject, body, settings.DEFAULT_FROM_EMAIL, [row.recipient.email])
        self.attach_alternative(html, 'text/html')
        self.logo_id = logo_id

    def message(self, **kwargs):
        message = super().message(**kwargs)
        html = message.get_body(preferencelist=('html',))
        # Scope the inline image to the HTML alternative.
        html.add_related(logo_bytes(), maintype='image', subtype='png',
                         cid=self.logo_id, disposition='inline')
        return message


def send_notification_email(row):
    subject, body, html, logo_id = notification_email(row)
    return WorkflowEmail(row, subject, body, html, logo_id).send()


def notification_email(row):
    if row.event in ('application_received', 'score_ready'):
        context = recruiter_email_context(row)
        text_template = 'recruiter_workflow'
    else:
        context = candidate_email_context(row)
        text_template = 'candidate_workflow'
    logo_id = make_msgid(domain='skillsense.local')
    context['logo_url'] = f'cid:{logo_id[1:-1]}'
    return (
        context['heading'],
        render_to_string(f'emails/{text_template}.txt', context).strip(),
        render_to_string('emails/workflow.html', context),
        logo_id,
    )


def https_workspace_url(url):
    try:
        parts = urlsplit(url)
        if parts.scheme == 'https' and parts.hostname and parts.username is None and parts.password is None:
            return url
    except ValueError:
        pass
    return ''


def recruiter_email_context(row):
    received = row.event == 'application_received'
    if received:
        application = Application.objects.select_related('job__recruiter').filter(
            pk=row.resource_id, job__recruiter__user_id=row.recipient_id,
        ).first()
        event_at = application.created_at if application else None
    else:
        score = ScoreRevision.objects.select_related('application__job__recruiter').filter(
            pk=row.resource_id,
            status='COMPLETE',
            application__job__recruiter__user_id=row.recipient_id,
        ).first()
        application = score.application if score else None
        event_at = score.completed_at if score else None

    return {
        'heading': 'Application received' if received else 'Combined score ready',
        'intro': (
            'A candidate applied for one of your open roles.'
            if received else
            'SkillSense has combined the candidate’s screening and interview evaluations. The result is ready for your review.'
        ),
        'job_title': application.job.title if application else '',
        'company_name': application.job.recruiter.company_name if application else '',
        'event_label': 'Received' if received else 'Score generated',
        'event_at': event_at,
        'next_step': (
            'In the recruiter workspace, open Pipeline to review the application, resume, and screening status.'
            if received else
            'In the recruiter workspace, open Interview review to see the combined score, how it was calculated, and the supporting interview evidence.'
        ),
        'workspace_label': 'Recruiter workspace',
        'workspace_url': https_workspace_url(settings.RECRUITER_EMAIL_WORKSPACE_URL),
        'button_label': 'Open recruiter workspace',
        'accent': '#1d4ed8',
        'panel_color': '#eef4ff',
        'panel_border': '#dbe7fd',
        'footer': 'Candidate details are available after you sign in to SkillSense.',
    }


def candidate_email_context(row):
    heading, intro = EVENT_MESSAGES[row.event]
    application = None
    event_at = None
    event_label = ''
    section = 'Application status'
    next_step = 'Sign in to SkillSense and open Applications to see the latest update for this role.'
    if row.event == "interview_scheduled":
        section = 'Interview lobby'
        next_step = 'Sign in to SkillSense and open Interview lobby. Check your interview details and test your camera and microphone before you begin.'
        interview = Interview.objects.select_related('application__job__recruiter').filter(
            pk=row.resource_id, application__candidate_id=row.recipient_id,
        ).first()
        if interview:
            heading = 'Your SkillSense interview is scheduled'
            application = interview.application
            intro = f'Your interview for {role_name(application)} is scheduled.'
            if interview.deadline_at:
                event_label, event_at = 'Complete by', interview.deadline_at
                next_step = 'Sign in to SkillSense and open Interview lobby to start any time before the deadline. Check your camera and microphone before you begin.'
            elif interview.scheduled_at:
                event_label, event_at = 'Starts at', interview.scheduled_at
    elif row.event == "application_status_changed":
        application = Application.objects.select_related('job__recruiter').filter(
            pk=row.resource_id, candidate_id=row.recipient_id,
        ).first()
        if application:
            outcome = decision_outcome(application, row.revision)
            if outcome == 'HIRE':
                heading = 'Congratulations on your SkillSense application'
                intro = f'The hiring team has selected you for {role_name(application)}.'
                next_step = 'Sign in to SkillSense to view the decision. Look for a follow-up from the hiring team about next steps.'
            elif outcome == 'REJECT':
                heading = 'Decision on your SkillSense application'
                intro = 'The hiring team has decided to move forward with other candidates. Thank you for the time you put into your application.'
    else:
        section = 'Interview feedback'
        report = FeedbackReport.objects.select_related(
            'evaluation__interview__application__job__recruiter',
        ).filter(pk=row.resource_id, evaluation__interview__application__candidate_id=row.recipient_id).first()
        if report:
            application = report.evaluation.interview.application
        if row.event == 'feedback_released':
            next_step = 'Sign in to SkillSense and open Feedback to read the report for your interview.'
        else:
            next_step = 'Sign in to SkillSense and open Feedback to check the current report status.'

    return {
        'heading': heading,
        'intro': intro,
        'first_name': row.recipient.first_name.strip(),
        'section': section,
        'is_candidate': True,
        'job_title': application.job.title if application else '',
        'company_name': application.job.recruiter.company_name if application else '',
        'event_label': event_label,
        'event_at': event_at,
        'next_step': next_step,
        'workspace_label': 'Candidate workspace',
        'workspace_url': https_workspace_url(settings.CANDIDATE_EMAIL_WORKSPACE_URL),
        'button_label': 'Open candidate workspace',
        'accent': '#0f766e',
        'panel_color': '#effaf7',
        'panel_border': '#ccebe2',
        'footer': 'You received this update from SkillSense about your application.',
    }


def role_name(application):
    title = application.job.title
    company = application.job.recruiter.company_name.strip()
    return f'{title} at {company}' if company else title


def decision_outcome(application, revision):
    if application.status == Application.Status.REJECTED and revision == str(application.version):
        return "REJECT"
    if application.status != Application.Status.DECISION:
        return None

    # A replacement decision can have a different outcome from the first decision.
    action = application.workflow_actions.filter(
        action="decision.recorded",
    ).order_by("-expected_version").first()
    if action:
        return action.details.get("outcome") if revision == str(action.expected_version + 1) else None

    decision = getattr(application, "hiring_decision", None)
    if decision and revision == str(decision.application_version):
        return decision.outcome
    return None
