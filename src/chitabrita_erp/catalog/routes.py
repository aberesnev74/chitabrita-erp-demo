"""Маршруты каталога: список, форма новой карточки и форма изменения.

`GET /catalog` только читает представления. `GET /catalog/new`, `POST
/catalog`, `GET /catalog/{cat}/edit` и `POST /catalog/{cat}` показывают
форму и вызывают сервис: запись идёт одной транзакцией через оркестратор,
прямого DML у `app_api` нет. Формы требуют действующий CSRF-токен и сессию,
как и остальные записи под сессией.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from chitabrita_erp.auth.csrf import issue_csrf_token, validate_csrf_token
from chitabrita_erp.auth.routes import _form_fields, current_session
from chitabrita_erp.auth.sessions import user_has_role
from chitabrita_erp.catalog.service import (
    DEFAULT_CHANNEL,
    CatalogDraft,
    ConfigurationError,
    EditConflict,
    ItemNotFound,
    ItemReadOnly,
    create_catalog_item,
    update_catalog_item,
)
from chitabrita_erp.catalog.views import (
    CATALOG_STATUSES,
    DEFAULT_PAGE_SIZE,
    CatalogPage,
    GroupRow,
    first_active_point,
    get_catalog_edit_item,
    get_current_price,
    list_catalog,
    list_groups,
)
from chitabrita_erp.db import AppEngines

router = APIRouter()

# Статусы, которые показывает фильтр: подписи совпадают с шаблоном.
STATUS_LABELS: dict[str, str] = {
    "legacy_imported": "Импортирована",
    "core_managed": "Управляемая",
}
STATUS_OPTIONS: tuple[tuple[str, str], ...] = tuple(STATUS_LABELS.items())


def _page_url(
    *, page: int, search: str, group_id: int | None, selected_status: str | None
) -> str:
    """Ссылка на страницу с сохранением действующих фильтров."""
    params: list[tuple[str, str]] = []
    if search:
        params.append(("q", search))
    if group_id is not None:
        params.append(("group_id", str(group_id)))
    if selected_status:
        params.append(("status", selected_status))
    params.append(("page", str(page)))
    return "/catalog?" + urlencode(params)


def _service_unavailable() -> PlainTextResponse:
    return PlainTextResponse(
        "Сервис временно недоступен.",
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


# Роли, которым доступна закупочная цена и запись карточки.
MANAGER_ROLES: tuple[str, ...] = ("manager", "owner")


def _card_role_allowed(engines: AppEngines, user_id: int) -> bool | None:
    """Есть ли у пользователя роль manager или owner.

    `None` означает, что роли проверить не удалось: база доступа недоступна.
    """
    try:
        with engines.access.connect() as connection:
            return any(
                user_has_role(connection, user_id, role) for role in MANAGER_ROLES
            )
    except SQLAlchemyError:
        return None


def _require_card_role(request: Request, user_id: int) -> Response | None:
    """Проверить роль перед показом или изменением закупочной цены."""
    engines: AppEngines | None = getattr(request.app.state, "engines", None)
    if engines is None:
        return _service_unavailable()
    allowed = _card_role_allowed(engines, user_id)
    if allowed is None:
        return _service_unavailable()
    if not allowed:
        return PlainTextResponse(
            "Недостаточно прав.", status_code=status.HTTP_403_FORBIDDEN
        )
    return None


def _parse_group_id(value: str | None) -> int | None:
    """Разобрать `group_id` из формы; пустое значение — «все группы».

    Список отправляет выбранную группу через `select`, поэтому «Все группы»
    приходит пустой строкой. Пустое или нечисловое значение не ошибка
    страницы: фильтр просто не применяется.
    """
    if not value:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 1 else None


@router.get("/catalog", include_in_schema=False)
def catalog_list_page(
    request: Request,
    q: str = Query("", max_length=100),
    group_id: str | None = Query(None, max_length=20),
    status_filter: str | None = Query(None, alias="status", max_length=32),
    page: int = Query(1, ge=1),
) -> Response:
    """Список каталога с поиском по названию и CAT, фильтрами и страницами."""
    session = current_session(request)
    if session is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    _, record = session

    api_engine: Engine | None = getattr(request.app.state, "api_engine", None)
    if api_engine is None:
        return _service_unavailable()

    search = q.strip()
    selected_group_id = _parse_group_id(group_id)
    selected_status = status_filter if status_filter in CATALOG_STATUSES else None

    try:
        with api_engine.connect() as connection:
            page_data: CatalogPage = list_catalog(
                connection,
                search=search,
                group_id=selected_group_id,
                status=selected_status,
                page=page,
                page_size=DEFAULT_PAGE_SIZE,
            )
            groups = list_groups(connection)
    except SQLAlchemyError:
        return _service_unavailable()

    prev_url = (
        _page_url(
            page=page_data.page - 1,
            search=search,
            group_id=selected_group_id,
            selected_status=selected_status,
        )
        if page_data.has_prev
        else None
    )
    next_url = (
        _page_url(
            page=page_data.page + 1,
            search=search,
            group_id=selected_group_id,
            selected_status=selected_status,
        )
        if page_data.has_next
        else None
    )

    return request.app.state.templates.TemplateResponse(
        request,
        "catalog_list.html",
        {
            "username": record.username,
            "page": page_data,
            "groups": groups,
            "search": search,
            "selected_group_id": selected_group_id,
            "selected_status": selected_status,
            "status_options": STATUS_OPTIONS,
            "prev_url": prev_url,
            "next_url": next_url,
        },
    )


@dataclass
class _FormValues:
    """Поля формы как строки: ошибка ввода не должна терять введённое."""

    name: str = ""
    group_id: int | None = None
    unit: str = "шт"
    price: str = ""
    cost_price: str = ""
    sellable: bool = True
    type: str = "resale"
    tax: str = ""
    measure_name: str = ""


def _optional_text(value: str | None) -> str | None:
    """Пустая строка формы означает «не задано»."""
    text = (value or "").strip()
    return text or None


def _to_decimal(value: str | None, label: str, *, required: bool) -> Decimal | None:
    """Разобрать десятичное число; запятая принимается как разделитель."""
    raw = (value or "").strip().replace(",", ".")
    if not raw:
        if required:
            raise ValueError(f"{label}: укажите число.")
        return None
    try:
        parsed = Decimal(raw)
    except InvalidOperation as error:
        raise ValueError(f"{label}: нужно число.") from error
    if not parsed.is_finite():
        raise ValueError(f"{label}: нужно конечное число.")
    return parsed


def _parse_group(value: str | None) -> int | None:
    """Идентификатор группы из формы; пустое значение — без группы."""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        parsed = int(raw)
    except ValueError as error:
        raise ValueError("Группа указана неверно.") from error
    if parsed <= 0:
        raise ValueError("Группа указана неверно.")
    return parsed


def _lenient_group(value: str | None) -> int | None:
    """Разбор группы для повторного показа формы без ошибки."""
    try:
        return _parse_group(value)
    except ValueError:
        return None


def _parse_version(value: str | None) -> int:
    """Ожидаемая версия карточки из скрытого поля формы."""
    raw = (value or "").strip()
    try:
        parsed = int(raw)
    except ValueError as error:
        raise ValueError("Версия карточки указана неверно.") from error
    if parsed <= 0:
        raise ValueError("Версия карточки указана неверно.")
    return parsed


def _lenient_version(value: str | None) -> int | None:
    """Версия для повторного показа формы: ошибка разбора не мешает странице."""
    try:
        return _parse_version(value)
    except ValueError:
        return None


def _values_from_fields(fields: dict[str, str]) -> _FormValues:
    """Собрать поля формы без строгой проверки значений."""
    return _FormValues(
        name=fields.get("name", ""),
        group_id=_lenient_group(fields.get("group_id")),
        unit=fields.get("unit", ""),
        price=fields.get("price", ""),
        cost_price=fields.get("cost_price", ""),
        sellable="sellable" in fields,
        type=fields.get("type", "resale"),
        tax=fields.get("tax", ""),
        measure_name=fields.get("measure_name", ""),
    )


def _draft_from_values(values: _FormValues) -> CatalogDraft:
    """Строгий разбор формы в `CatalogDraft`; ошибки — `ValueError`."""
    price = _to_decimal(values.price, "Продажная цена", required=True)
    if price is None:  # required=True уже поднял бы ошибку
        raise ValueError("Продажная цена: укажите число.")
    cost_price = _to_decimal(values.cost_price, "Закупочная цена", required=False)
    return CatalogDraft(
        name=values.name,
        group_id=values.group_id,
        unit=values.unit,
        price=price,
        cost_price=cost_price,
        sellable=values.sellable,
        type=values.type.strip(),
        tax=_optional_text(values.tax),
        measure_name=_optional_text(values.measure_name),
    )


def _load_groups(api_engine: Engine) -> list[GroupRow] | None:
    """Группы для выбора; `None`, если база недоступна."""
    try:
        with api_engine.connect() as connection:
            return list_groups(connection)
    except SQLAlchemyError:
        return None


def _load_price_unusual(api_engine: Engine, cat: str) -> bool:
    """Признак необычной действующей цены для повторного показа формы.

    Чтение идёт тем же разрешённым путём, что и на первичном рендере:
    `pricing.price_current` через роль `app_api`. Ошибка вспомогательного
    чтения не должна подменять исходный статус ответа, поэтому тогда
    возвращается `False`.
    """
    try:
        with api_engine.connect() as connection:
            point = first_active_point(connection)
            if point is None:
                return False
            price = get_current_price(
                connection,
                cat=cat,
                point_id=point.id,
                channel=DEFAULT_CHANNEL,
            )
    except SQLAlchemyError:
        return False
    return price is not None and price.is_unusual


def _render_form(
    request: Request,
    *,
    username: str,
    csrf_token: str,
    mode: str,
    cat: str,
    values: _FormValues,
    groups: list[GroupRow],
    expected_version: int | str | None = None,
    form_key: str | None = None,
    card_status: str | None = None,
    error: str | None = None,
    saved: bool = False,
    read_only: bool = False,
    price_unusual: bool = False,
    http_status: int = status.HTTP_200_OK,
) -> Response:
    """Показать форму карточки с текущими значениями и сообщением."""
    return request.app.state.templates.TemplateResponse(
        request,
        "catalog_form.html",
        {
            "username": username,
            "csrf_token": csrf_token,
            "mode": mode,
            "cat": cat,
            "values": values,
            "groups": groups,
            "expected_version": expected_version if expected_version is not None else "",
            "form_key": form_key or "",
            "card_status": card_status,
            "error": error,
            "saved": saved,
            "read_only": read_only,
            "price_unusual": price_unusual,
        },
        status_code=http_status,
    )


def _render_create_error(
    request: Request,
    *,
    username: str,
    csrf_token: str,
    api_engine: Engine,
    values: _FormValues,
    form_key: str,
    error: str,
    http_status: int,
) -> Response:
    """Повторно показать форму создания с сообщением об ошибке.

    Ошибка чтения групп не должна подменять исходный статус ответа: форма
    показывается без вариантов групп, сообщение сохраняется.
    """
    groups = _load_groups(api_engine) or []
    return _render_form(
        request,
        username=username,
        csrf_token=csrf_token,
        mode="create",
        cat="",
        values=values,
        groups=groups,
        form_key=form_key,
        error=error,
        http_status=http_status,
    )


def _render_update_error(
    request: Request,
    *,
    username: str,
    csrf_token: str,
    api_engine: Engine,
    cat: str,
    values: _FormValues,
    expected_version: int | None,
    error: str,
    http_status: int,
) -> Response:
    """Повторно показать форму изменения с сообщением об ошибке.

    Ошибка чтения групп не должна подменять 404 или 409: форма показывается
    без вариантов групп, исходный статус и сообщение сохраняются. Признак
    необычной действующей цены перечитывается, чтобы предупреждение не
    исчезало после ошибки валидации.
    """
    groups = _load_groups(api_engine) or []
    return _render_form(
        request,
        username=username,
        csrf_token=csrf_token,
        mode="edit",
        cat=cat,
        values=values,
        groups=groups,
        expected_version=expected_version,
        # Новый рендер после ошибки — новая форма и новый nonce.
        form_key=secrets.token_urlsafe(18),
        error=error,
        price_unusual=_load_price_unusual(api_engine, cat),
        http_status=http_status,
    )


@router.get("/catalog/new", include_in_schema=False)
def catalog_new_page(request: Request) -> Response:
    """Пустая форма новой карточки с ключом формы для защиты от повтора."""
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
    groups = _load_groups(api_engine)
    if groups is None:
        return _service_unavailable()

    return _render_form(
        request,
        username=record.username,
        csrf_token=issue_csrf_token(session_token),
        mode="create",
        cat="",
        values=_FormValues(),
        groups=groups,
        form_key=secrets.token_urlsafe(18),
    )


@router.get("/catalog/{cat}/edit", include_in_schema=False)
def catalog_edit_page(request: Request, cat: str) -> Response:
    """Форма изменения карточки; импортированная карточка — только для чтения."""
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
        with api_engine.connect() as connection:
            item = get_catalog_edit_item(connection, cat)
            groups = list_groups(connection)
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
    except SQLAlchemyError:
        return _service_unavailable()

    if item is None:
        return PlainTextResponse(
            "Карточка не найдена.", status_code=status.HTTP_404_NOT_FOUND
        )

    values = _FormValues(
        name=item.name,
        group_id=item.group_id,
        unit=item.unit,
        price=format(price.value, "f") if price is not None else "",
        cost_price=format(item.cost_price, "f") if item.cost_price is not None else "",
        sellable=item.sellable,
        type=item.type,
        tax=item.tax or "",
        measure_name=item.measure_name or "",
    )
    return _render_form(
        request,
        username=record.username,
        csrf_token=issue_csrf_token(session_token),
        mode="edit",
        cat=item.cat,
        values=values,
        groups=groups,
        expected_version=item.version,
        # Одноразовый nonce формы правки: повторная отправка того же рендера
        # даёт тот же ключ и не создаёт вторую операцию.
        form_key=secrets.token_urlsafe(18),
        card_status="draft" if item.draft else "ready",
        saved=request.query_params.get("saved") == "1",
        read_only=item.status != "core_managed",
        price_unusual=price is not None and price.is_unusual,
    )


@router.post("/catalog", include_in_schema=False)
async def catalog_create(request: Request) -> Response:
    """Создать карточку и цену; повторная отправка формы не создаёт второй CAT."""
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

    values = _values_from_fields(fields)
    form_key = (fields.get("form_key") or "").strip()
    if not form_key:
        return _render_create_error(
            request,
            username=record.username,
            csrf_token=issue_csrf_token(session_token),
            api_engine=api_engine,
            values=values,
            form_key=secrets.token_urlsafe(18),
            error="Форма устарела. Откройте создание карточки заново.",
            http_status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        payload = _draft_from_values(values)
        cat = create_catalog_item(
            api_engine, payload, record.user_id, form_key=form_key
        )
    except ValueError as error:
        return _render_create_error(
            request,
            username=record.username,
            csrf_token=issue_csrf_token(session_token),
            api_engine=api_engine,
            values=values,
            form_key=form_key,
            error=str(error),
            http_status=status.HTTP_400_BAD_REQUEST,
        )
    except LookupError as error:
        return _render_create_error(
            request,
            username=record.username,
            csrf_token=issue_csrf_token(session_token),
            api_engine=api_engine,
            values=values,
            form_key=form_key,
            error=str(error),
            http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    except ConfigurationError:
        return _service_unavailable()
    except SQLAlchemyError:
        return _service_unavailable()

    return RedirectResponse(
        url=f"/catalog/{cat}/edit?saved=1", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/catalog/{cat}", include_in_schema=False)
async def catalog_update(request: Request, cat: str) -> Response:
    """Изменить карточку при совпадении версии; конфликт ничего не пишет."""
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

    values = _values_from_fields(fields)
    expected_version = _lenient_version(fields.get("expected_version"))
    form_key = (fields.get("form_key") or "").strip()
    if not form_key:
        return _render_update_error(
            request,
            username=record.username,
            csrf_token=issue_csrf_token(session_token),
            api_engine=api_engine,
            cat=cat,
            values=values,
            expected_version=expected_version,
            error="Форма устарела. Откройте карточку заново.",
            http_status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        payload = _draft_from_values(values)
        version = _parse_version(fields.get("expected_version"))
        update_catalog_item(
            api_engine, cat, payload, version, record.user_id, form_key=form_key
        )
    except EditConflict:
        return _render_update_error(
            request,
            username=record.username,
            csrf_token=issue_csrf_token(session_token),
            api_engine=api_engine,
            cat=cat,
            values=values,
            expected_version=expected_version,
            error=(
                "Карточку изменил другой пользователь. "
                "Откройте её заново и повторите изменение."
            ),
            http_status=status.HTTP_409_CONFLICT,
        )
    except ItemReadOnly:
        return _render_update_error(
            request,
            username=record.username,
            csrf_token=issue_csrf_token(session_token),
            api_engine=api_engine,
            cat=cat,
            values=values,
            expected_version=expected_version,
            error="Импортированная карточка только для чтения.",
            http_status=status.HTTP_403_FORBIDDEN,
        )
    except ItemNotFound:
        return _render_update_error(
            request,
            username=record.username,
            csrf_token=issue_csrf_token(session_token),
            api_engine=api_engine,
            cat=cat,
            values=values,
            expected_version=expected_version,
            error="Карточка не найдена.",
            http_status=status.HTTP_404_NOT_FOUND,
        )
    except ValueError as error:
        return _render_update_error(
            request,
            username=record.username,
            csrf_token=issue_csrf_token(session_token),
            api_engine=api_engine,
            cat=cat,
            values=values,
            expected_version=expected_version,
            error=str(error),
            http_status=status.HTTP_400_BAD_REQUEST,
        )
    except LookupError as error:
        return _render_update_error(
            request,
            username=record.username,
            csrf_token=issue_csrf_token(session_token),
            api_engine=api_engine,
            cat=cat,
            values=values,
            expected_version=expected_version,
            error=str(error),
            http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    except ConfigurationError:
        return _service_unavailable()
    except SQLAlchemyError:
        return _service_unavailable()

    return RedirectResponse(
        url=f"/catalog/{cat}/edit?saved=1", status_code=status.HTTP_303_SEE_OTHER
    )


__all__ = ["router"]
