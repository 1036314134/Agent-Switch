"""Retired browser credentials must never trigger a claim or balance request."""
import unittest
from unittest.mock import patch

from agent_switch import chatflows


class RetiredDailyAuthTests(unittest.TestCase):
    def test_saved_browser_modes_never_open_chrome_or_reuse_credentials(self):
        with patch('subprocess.run') as launch, patch('agent_switch.chatflows.json_request') as request:
            for adapter, origin in (('chatflows', chatflows.ORIGIN), ('check_in', chatflows.LIGHT_ORIGIN)):
                for mode in ('chrome', 'cookie'):
                    with self.subTest(adapter=adapter, mode=mode):
                        site = {'base_url': origin, 'adapter': adapter, 'auth_mode': mode,
                                'page_path': chatflows.FORMATS[adapter]['page_path']}
                        secret = {'credential': 'session=fixture', 'origin': origin}
                        self.assertEqual(chatflows.checkin(site, secret)['status'], 'error')
                        self.assertEqual(chatflows.balance(site, secret)['status'], 'unavailable')
        launch.assert_not_called()
        request.assert_not_called()
