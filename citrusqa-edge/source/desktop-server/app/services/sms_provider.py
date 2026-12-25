"""Alibaba Cloud PNVS verification client."""
import json
import os
from hmac import compare_digest

from ..errors import ApiError

EXPIRES_IN = 300
RETRY_AFTER = 60


def unavailable():
    return ApiError("sms_unavailable", "短信验证暂不可用，请稍后再试", 503)


class AliyunSms:
    def __init__(self, realm):
        access_key = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "").strip()
        access_secret = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "").strip()
        self.sign = os.environ.get("CITRUS_SMS_SIGN_NAME", "").strip() or "速通互联验证码"
        self.template = os.environ.get("CITRUS_SMS_TEMPLATE_CODE", "").strip() or "100001"
        self.scheme = os.environ.get(f"CITRUS_SMS_{realm.upper()}_SCHEME_NAME", "").strip() or None
        if (os.environ.get("CITRUS_SMS_ENABLED") != "1" or not access_key or not access_secret
                or (self.scheme and len(self.scheme) > 20)):
            raise unavailable()
        try:
            from alibabacloud_dypnsapi20170525.client import Client
            from alibabacloud_dypnsapi20170525 import models
            from alibabacloud_tea_openapi.models import Config
            from alibabacloud_tea_util.models import RuntimeOptions

            self.client = Client(Config(access_key_id=access_key, access_key_secret=access_secret,
                                        protocol="HTTPS", endpoint="dypnsapi.aliyuncs.com",
                                        connect_timeout=2500, read_timeout=4500))
            self.models = models
            self.runtime = RuntimeOptions(autoretry=False, max_attempts=1, connect_timeout=2500, read_timeout=4500)
        except Exception:
            raise unavailable() from None

    def _call(self, operation, request):
        try:
            result = operation(request, self.runtime).body
            if result.code == "OK" and result.success is True:
                return result
        except Exception:
            pass
        raise unavailable()

    def send(self, phone, challenge):
        # Separate signup and recovery challenges can overlap on the PNVS default scheme.
        request = self.models.SendSmsVerifyCodeRequest(
            scheme_name=self.scheme, country_code="86", phone_number=phone[3:],
            sign_name=self.sign, template_code=self.template,
            template_param=json.dumps({"code": "##code##", "min": "5"}), out_id=challenge,
            code_length=6, code_type=1, valid_time=EXPIRES_IN, duplicate_policy=2,
            interval=RETRY_AFTER, return_verify_code=False, auto_retry=0,
        )
        self._call(self.client.send_sms_verify_code_with_options, request)

    def verify(self, phone, challenge, code):
        request = self.models.CheckSmsVerifyCodeRequest(
            scheme_name=self.scheme, country_code="86", phone_number=phone[3:],
            out_id=challenge, verify_code=code,
        )
        model = self._call(self.client.check_sms_verify_code_with_options, request).model
        if model is None:
            raise unavailable()
        return (model.verify_result == "PASS" and isinstance(model.out_id, str)
                and compare_digest(model.out_id.encode(), challenge.encode()))
