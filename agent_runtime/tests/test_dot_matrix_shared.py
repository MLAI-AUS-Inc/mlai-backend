from django.test import SimpleTestCase

from agent_runtime import dot_matrix_shared


class PendingCandidatesQueryTests(SimpleTestCase):
    def test_query_compiles_with_text_keys(self):
        # The scheduler's native_matrix stage failed on every pass with
        # "Expression contains mixed types: TextField, CharField".
        sql, _params = dot_matrix_shared.pending_candidates().query.sql_with_params()
        self.assertIn("REPLACE", sql.upper())
