from django.test import SimpleTestCase

from agent_runtime import dot_matrix_shared


class PendingCandidatesQueryTests(SimpleTestCase):
    def test_query_builds_with_text_keys(self):
        # The scheduler's native_matrix stage failed on every pass with
        # "Expression contains mixed types: TextField, CharField", raised while
        # the query is built, before any database is touched.
        candidates = dot_matrix_shared.pending_candidates()
        self.assertEqual(candidates.model.__name__, "AgentInvocation")
