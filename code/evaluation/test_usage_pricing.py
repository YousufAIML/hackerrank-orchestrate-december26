import sys
import unittest
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from usage import complete_attempt_cost


class PricingTests(unittest.TestCase):
    def test_cache_retention_is_priced_once_and_reasoning_is_within_output(self):
        usage = {'input_tokens': 1000, 'output_tokens': 200,
                 'output_tokens_details': {'reasoning_tokens': 100},
                 'input_tokens_details': {'cached_tokens': 100, 'cache_write_tokens': 400,
                    'cache_write_tokens_details': {'ttl_30m_tokens': 300, 'ttl_12h_tokens': 100}}}
        self.assertEqual(complete_attempt_cost('gpt-6.1-terra', usage), Decimal('0.00213'))
        del usage['input_tokens_details']['cache_write_tokens_details']
        self.assertIsNone(complete_attempt_cost('gpt-6.1-terra', usage))


if __name__ == '__main__':
    unittest.main()
