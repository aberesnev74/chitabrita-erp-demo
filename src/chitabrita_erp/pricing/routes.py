"""Маршруты смены цены карточки: просмотр и запись.

Цена и её автор доступны только ролям `manager` и `owner`: используется тот
же гейт `_require_card_role`, что у карточки каталога. Неуполномоченный
пользователь получает `403` до чтения цены. Чтение идёт через представления
`app_api`, запись — одной транзакцией через `pricing.append_price` и
оркестратор. Форма мобильная, как остальные страницы среза.

Форма получает одноразовый nonce (`form_key`) на каждый рендер. Повторная
отправка того же рендера (двойной клик) передаёт тот же ключ и не создаёт
вторую цену, аудит или операцию; новый рендер — новое действие. Нулевая цена
показывается предупреждением «необычная», продажа при этом не запрещается.
"""

from __future__ import annotations

import secrets

from fastapi import APIRouter, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from chitabrita_erp.auth.csrf import issue_csrf_token, validate_csrf_token
from chitabrita_erp.auth.routes import _form_fields, current_session
from chitabrita_erp.catalog.routes import _require_card_role, _to_decimal
from chitabrita_erp.catalog.service import (
    ConfigurationError,
    ItemNotFound,
    ItemReadOnly,
)
from chitabrita_erp.catalog.views import (
    CatalogEditRow,
    CurrentPrice,
    first_active_point,
    get_catalog_edit_item,
    get_current_price,
)
from chitabrita_erp.pricing.service import DEFAULT_CHANNEL, append_price

router = APIRouter()

# Размер nonce формы цены; значение не секрет, но должно быть непредсказуемым.
FORM_KEY_BYTES = 18


def _service_unavailable() -> PlainTextResponse:
    return PlainTextResponse(
        "Сервис временно недоступен.",
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def _load_context(
    api_engine: Engine, cat: str
) -> tuple[CatalogEditRow | None, CurrentPrice | None]:
    """Карточка и действующая цена первой активной точки."""
    with api_engine.connect() as connection:
        item = get_catalog_edit_item(connection, cat)
        point = first_active_point(connection)
        price = (
            get_current_price(
                connection,
                cat=cat,
                point_id=point.id,
                channel=DEFAULT_CHANNEL,
            )
            if point is not None
            else None
        )
    return item, price


def _render_price(
    request: Request,
    *,
    username: str,
    csrf_token: str,
    item: CatalogEditRow,
    price: CurrentPrice | None,
    price_value: str,
    form_key: str = "",
    error: str | None = None,
    saved: bool = False,
    http_status: int = status.HTTP_200_OK,
) -> Response:
    """Показать форму цены с действующей ценой и сообщением.

    `form_key` — одноразовый nonce формы: повторная отправка того же рендера
    даёт тот же ключ и не создаёт вторую операцию.
    """
    return request.app.state.templates.TemplateResponse(
        request,
        "price_form.html",
        {
            "username": username,
            "csrf_token": csrf_token,
            "form_key": form_key,
            "cat": item.cat,
            "name": item.name,
            "sellable": item.sellable,
            "read_only": item.status != "core_managed",
            "current_price": (
                format(price.value, "f") if price is not None else None
            ),
            # Признак читается из представления `pricing.price_current`.
            "unusual": price is not None and price.is_unusual,
            "price_value": price_value,
            "error": error,
            "saved": saved,
        },
        status_code=http_status,
    )


def _render_persisted_state(
    request: Request,
    *,
    api_engine: Engine,
    cat: str,
    username: str,
    session_token: str,
    price_value: str,
    error: str,
    http_status: int,
) -> Response:
    """Повторно показать форму с сообщением, не теряя действующую цену."""
    try:
        item, price = _load_context(api_engine, cat)
    except SQLAlchemyError:
        return _service_unavailable()
    if item is None:
        return PlainTextResponse(
            "Карточка не найдена.", status_code=status.HTTP_404_NOT_FOUND
        )
    return _render_price(
        request,
        username=username,
        csrf_token=issue_csrf_token(session_token),
        item=item,
        price=price,
        price_value=price_value,
        # Новый рендер после ошибки — новая форма и новый nonce.
        form_key=secrets.token_urlsafe(FORM_KEY_BYTES),
        error=error,
        http_status=http_status,
    )


@router.get("/catalog/{cat}/price", include_in_schema=False)
def price_page(request: Request, cat: str) -> Response:
    """Форма смены цены; недопустимая роль не видит цену."""
    session = current_session(request)
    if session is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    session_token, record = session
    denied = _require_card_role(request, record.user_id)
    if denied is not None:
        return denied

    api_engine: Engine | None = getattr(request.app.state, "api_engine", None)
    if api_engine is None:
        return _service_unavailable()

    try:
        item, price = _load_context(api_engine, cat)
    except SQLAlchemyError:
        return _service_unavailable()

    if item is None:
        return PlainTextResponse(
            "Карточка не найдена.", status_code=status.HTTP_404_NOT_FOUND
        )

    return _render_price(
        request,
        username=record.username,
        csrf_token=issue_csrf_token(session_token),
        item=item,
        price=price,
        price_value="",
        form_key=secrets.token_urlsafe(FORM_KEY_BYTES),
        saved=request.query_params.get("saved") == "1",
    )


@router.post("/catalog/{cat}/price", include_in_schema=False)
async def price_update(request: Request, cat: str) -> Response:
    """Добавить новую действующую цену; форма требует CSRF и роль."""
    session = current_session(request)
    if session is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    session_token, record = session
    denied = _require_card_role(request, record.user_id)
    if denied is not None:
        return denied

    api_engine: Engine | None = getattr(request.app.state, "api_engine", None)
    if api_engine is None:
        return _service_unavailable()

    fields = await _form_fields(request)
    if not validate_csrf_token(session_token, fields.get("csrf_token", "")):
        return PlainTextResponse("Forbidden", status_code=status.HTTP_403_FORBIDDEN)

    form_key = (fields.get("form_key") or "").strip()
    if not form_key:
        return _render_persisted_state(
            request,
            api_engine=api_engine,
            cat=cat,
            username=record.username,
            session_token=session_token,
            price_value=(fields.get("price") or "").strip(),
            error="Форма устарела. Откройте форму цены заново.",
            http_status=status.HTTP_400_BAD_REQUEST,
        )

    price_value = (fields.get("price") or "").strip()
    try:
        value = _to_decimal(price_value, "Цена", required=True)
        if value is None:  # required=True уже поднял бы ошибку
            raise ValueError("Цена: укажите число.")
        with api_engine.connect() as connection:
            point = first_active_point(connection)
        if point is None:
            raise LookupError("нет активной точки продаж для цены")
        append_price(
            api_engine,
            cat,
            point.id,
            DEFAULT_CHANNEL,
            value,
            record.user_id,
            form_key=form_key,
        )
    except ItemReadOnly:
        return _render_persisted_state(
            request,
            api_engine=api_engine,
            cat=cat,
            username=record.username,
            session_token=session_token,
            price_value=price_value,
            error="Импортированная карточка: цена только для чтения.",
            http_status=status.HTTP_403_FORBIDDEN,
        )
    except ItemNotFound:
        return _render_persisted_state(
            request,
            api_engine=api_engine,
            cat=cat,
            username=record.username,
            session_token=session_token,
            price_value=price_value,
            error="Карточка не найдена.",
            http_status=status.HTTP_404_NOT_FOUND,
        )
    except ValueError as error:
        return _render_persisted_state(
            request,
            api_engine=api_engine,
            cat=cat,
            username=record.username,
            session_token=session_token,
            price_value=price_value,
            error=str(error),
            http_status=status.HTTP_400_BAD_REQUEST,
        )
    except LookupError as error:
        return _render_persisted_state(
            request,
            api_engine=api_engine,
            cat=cat,
            username=record.username,
            session_token=session_token,
            price_value=price_value,
            error=str(error),
            http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    except ConfigurationError:
        return _service_unavailable()
    except SQLAlchemyError:
        return _service_unavailable()

    return RedirectResponse(
        url=f"/catalog/{cat}/price?saved=1", status_code=status.HTTP_303_SEE_OTHER
    )


__all__ = ["router"]
