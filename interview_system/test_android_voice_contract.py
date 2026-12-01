"""Provider envelope compatibility; no live calls, transcripts, keys or media."""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.exceptions import ValidationError

from .live_transcript import accept_live_transcript
from .conversation_control import control, initialize_locked
from .models import (User, RecruiterProfile, CandidateProfile, Job, Resume,
                     Application, Interview, InterviewSession, Question)


@override_settings(RETELL_API_KEY='synthetic-server-key', RETELL_AGENT_ID='agent_fixture')
class RetellReconciliationContractTests(SimpleTestCase):
    def test_current_v3_metadata_filter_uses_explicit_equality_and_filters_identity(self):
        from .integrations.retell_client import find_interview_calls
        matching = {'call_id': 'call_fixture', 'agent_id': 'agent_fixture',
                    'metadata': {'interview_id': 'interview_fixture'}}
        response = Mock(status_code=200)
        response.json.return_value = {'items': [matching,
            {**matching, 'agent_id': 'foreign_agent'},
            {**matching, 'metadata': {'interview_id': 'foreign_interview'}}], 'has_more': False}
        with patch('interview_system.integrations.retell_client.requests.post', return_value=response) as post:
            self.assertEqual(find_interview_calls('interview_fixture'), [matching])
        self.assertEqual(post.call_args.kwargs['json']['filter_criteria']['metadata'], [
            {'type': 'string', 'op': 'eq', 'key': 'interview_id', 'value': 'interview_fixture'}])
        self.assertFalse(post.call_args.kwargs['allow_redirects'])
        response.close.assert_called_once()

    def test_partial_page_cannot_authorize_reconciliation(self):
        from .integrations.retell_client import find_interview_calls, RetellUnavailableError
        response = Mock(status_code=200)
        response.json.return_value = {'items': [{'call_id': 'call_fixture',
            'agent_id': 'agent_fixture', 'metadata': {'interview_id': 'interview_fixture'}}], 'has_more': True}
        with patch('interview_system.integrations.retell_client.requests.post', return_value=response):
            with self.assertRaises(RetellUnavailableError):
                find_interview_calls('interview_fixture')
        response.close.assert_called_once()


class NativeTranscriptEnvelopeTests(SimpleTestCase):
    def test_signed_envelope_can_carry_the_tool_stream_beside_the_call(self):
        from rest_framework.test import APIRequestFactory
        from .retell_webhook import RetellCallEndedView
        turns = [{'role': 'user', 'content': 'Synthetic answer'}]
        request = APIRequestFactory().post('/webhook/', {
            'event': 'transcript_updated', 'call': {'call_id': 'call_fixture'},
            'transcript_with_tool_calls': turns}, format='json')
        with patch('interview_system.retell_webhook.verify_webhook_signature', return_value=True), \
                patch('interview_system.live_transcript.accept_live_transcript') as accept:
            self.assertEqual(RetellCallEndedView.as_view()(request).status_code, 204)
        accept.assert_called_once_with({'call_id': 'call_fixture', 'transcript_with_tool_calls': turns})

    def deliver(self, call):
        row = SimpleNamespace(interview=SimpleNamespace(retell_session_id='call_fixture'),
                              cursor=0, questions=[{}, {}], stop_requested_at=None)
        with patch('interview_system.live_transcript.InterviewConversation.objects.select_related') as query, \
                patch('interview_system.live_transcript.cache.add', return_value=True), \
                patch('interview_system.live_transcript.cache.get', return_value=None), \
                patch('interview_system.live_transcript.cache.delete'), \
                patch('interview_system.live_transcript.cache.set') as save:
            query.return_value.filter.return_value.first.return_value = row
            accept_live_transcript(call)
            return save.call_args.args[1]

    def test_documented_tool_inclusive_transcript_filters_tool_evidence(self):
        saved = self.deliver({'call_id': 'call_fixture', 'transcript_with_tool_calls': [
            {'role': 'agent', 'content': 'Synthetic question'},
            {'role': 'tool_call_result', 'content': 'Must not become candidate evidence'},
            {'role': 'user', 'content': 'Synthetic answer', 'words': [{'end': 12.5}]},
        ]})
        self.assertEqual(saved['position'], (12.5, 2))
        self.assertEqual([turn['role'] for turn in saved['turns']], ['agent', 'user'])
        self.assertEqual(len(saved['turns']), 2)

    def test_existing_transcript_object_keeps_precedence(self):
        saved = self.deliver({'call_id': 'call_fixture', 'transcript_object': [
            {'role': 'user', 'content': 'Canonical answer'}],
            'transcript_with_tool_calls': [{'role': 'user', 'content': 'Different stream'}]})
        self.assertEqual(saved['turns'], [{'role': 'user', 'content': 'Canonical answer'}])

    def test_invalid_or_oversized_streams_fail_closed(self):
        for fields in ({'transcript_with_tool_calls': 'invalid'},
                       {'transcript_with_tool_calls': [{}] * 10001},
                       {'transcript_object': {}, 'transcript_with_tool_calls': []}):
            with self.subTest(fields=list(fields)):
                with self.assertRaises(ValidationError):
                    self.deliver({'call_id': 'call_fixture', **fields})


class AcknowledgedPromptRecoveryTests(TestCase):
    def setUp(self):
        # Self-contained fixture: this retained test must not depend on ignored
        # local test modules or dispatch screening/provider work.
        recruiter = RecruiterProfile.objects.create(user=User.objects.create(
            clerk_id='android-contract-recruiter', email='recruiter@example.test', role='RECRUITER'))
        candidate = CandidateProfile.objects.create(user=User.objects.create(
            clerk_id='android-contract-candidate', email='candidate@example.test', role='CANDIDATE'))
        job = Job.objects.create(recruiter=recruiter, title='Synthetic test', description='Synthetic',
            requirements='Retries', location='Test', job_type='REMOTE', experience_level='ENTRY')
        resume = Resume.objects.create(candidate=candidate, file='synthetic-test.pdf', status='STORED')
        app = Application(candidate=candidate, job=job, resume=resume, status='IN_PROGRESS')
        Application.objects.bulk_create([app])
        self.interview = Interview.objects.create(application=app, status='LIVE', retell_session_id='call_test')
        InterviewSession.objects.create(interview=self.interview, video_required=True)
        self.question = Question.objects.create(interview=self.interview, position=0, approved=True,
            text='How would you retry a failed job?', category='TECHNICAL', source='MANUAL')
        self.last = Question.objects.create(interview=self.interview, position=1, approved=True,
            text='How would you prevent duplicate writes?', category='TECHNICAL', source='MANUAL')
        self.guard = initialize_locked(self.interview)
        self.enterContext(patch('interview_system.conversation_control.dispatch_stop'))

    def request(self, action='current', question=None, evidence=None, turns=None):
        args = {'action': action}
        if question:
            args['question_id'] = str(question.pk)
        if evidence is not None:
            args['evidence'] = evidence
        return {'name': 'interview_control', 'call': {
            'call_id': 'call_test', 'transcript_object': turns or []}, 'args': args}

    def committed(self):
        turns = [{'role': 'agent', 'content': self.question.text},
                 {'role': 'user', 'content': 'Synthetic bounded retry answer.'}]
        original = self.request('answer', self.question, turns[-1]['content'], turns)
        result = control(original)
        request = self.request('recover', turns=turns)
        request['call']['transcript_with_tool_calls'] = [
            {'role': 'tool_call_invocation', 'name': 'interview_control',
             'tool_call_id': 'fixture-tool', 'arguments': json.dumps(original['args'])},
            {'role': 'tool_call_result', 'tool_call_id': 'fixture-tool',
             'successful': True, 'content': json.dumps(result)},
        ]
        return request

    def test_opening_requires_readiness_and_asks_the_approved_question_once(self):
        turns = [{'role': 'agent', 'content': 'Tell me when you are ready to start.'},
                 {'role': 'user', 'content': 'I need more time.'}]
        self.assertEqual(control(self.request('start', self.question, turns=turns))['speech_action'], 'WAIT')
        turns.append({'role': 'user', 'content': "Yes, I'm ready to start."})
        payload = self.request('start', self.question, turns=turns)
        result = control(payload)
        self.assertEqual(result['speak_text'], f'Question 1. {self.question.text}')
        self.assertEqual(control(payload)['speech_action'], 'WAIT')
        self.guard.refresh_from_db()
        self.assertEqual(self.guard.cursor, 0)
        self.assertEqual(self.guard.progress[str(self.question.pk)]['status'], 'AWAITING_ANSWER')

    def test_readiness_sent_to_answer_tool_recovers_unspoken_opening(self):
        from .conversation_protocol import ANSWER_TOOL

        payload = {'name': ANSWER_TOOL, 'args': {'question_id': str(self.question.pk)},
                   'call': {'call_id': 'call_test', 'transcript_object': [
                       {'role': 'agent', 'content': 'Tell me when you are ready to start.'},
                       {'role': 'user', 'content': "Let's begin."},
                   ]}}
        self.assertEqual(control(payload)['speech_action'], 'ASK_QUESTION')
        self.guard.refresh_from_db()
        self.assertEqual(self.guard.cursor, 0)

    def test_recover_without_an_answer_submission_redirects_to_submit(self):
        turns = [{'role': 'agent', 'content': self.question.text},
                 {'role': 'user', 'content': 'I use bounded retries with backoff.'}]
        result = control(self.request('recover', turns=turns))
        self.assertEqual(result['speech_action'], 'WAIT')
        self.assertIn('call submit_interview_answer', result['instruction'])
        self.guard.refresh_from_db()
        self.assertEqual(self.guard.cursor, 0)

    def test_committed_unspoken_question_replays_once_without_advancing(self):
        request = self.committed()
        result = control(request)
        self.assertEqual(result['speech_action'], 'ASK_QUESTION')
        self.assertEqual(result['current_question']['id'], str(self.last.pk))
        request['call']['metadata'] = {'different_delivery': True}
        self.assertEqual(control(request)['speech_action'], 'WAIT')
        self.guard.refresh_from_db()
        self.assertEqual(self.guard.cursor, 1)

    def test_spoken_prompt_and_changed_answer_are_not_recovered(self):
        request = self.committed()
        request['call']['transcript_object'].append({'role': 'agent', 'content': self.last.text})
        self.assertEqual(control(request)['speech_action'], 'WAIT')
        request['call']['transcript_object'] = request['call']['transcript_object'][:2]
        request['call']['transcript_object'][1]['content'] = 'Different evidence'
        self.assertEqual(control(request)['speech_action'], 'WAIT')

    def test_unrelated_or_failed_tool_result_cannot_authorize_playback(self):
        request = self.committed()
        request['call']['transcript_with_tool_calls'][-1]['content'] = '{}'
        self.assertEqual(control(request)['speech_action'], 'WAIT')
