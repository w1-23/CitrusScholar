"""Authenticated discovery of models available to a supplied provider credential."""

from fastapi import APIRouter, Depends, Header, Request, Response

from ..deps import current_user, state_of
from ..errors import ApiError
from ..services.provider_discovery import DiscoveryError, discover
from ..services.users import User

router = APIRouter(prefix='/api/providers', tags=['providers'])

ERRORS = {
    'unknown_provider': (404, '未找到该厂商'),
    'invalid_key': (400, '请检查 API Key 的格式'),
    'provider_auth_failed': (400, '厂商未接受该 API Key'),
    'provider_rate_limited': (429, '厂商请求受限，请稍后重试'),
}


@router.post('/{provider}/models')
async def models(provider: str, request: Request, response: Response,
                 user: User = Depends(current_user), x_provider_key: str = Header(default='')) -> dict:
    state_of(request).limiter.hit(f'provider-discovery:{user.id}', limit=10)
    try:
        result = await discover(provider, x_provider_key)
    except DiscoveryError as error:
        status, message = ERRORS.get(error.code, (502, '暂时无法读取厂商的模型列表'))
        raise ApiError(error.code, message, status) from None
    response.headers['Cache-Control'] = 'no-store'
    return {'models': result}
