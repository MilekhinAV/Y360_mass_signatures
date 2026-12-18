#!/usr/bin/env python3
"""Массовая установка HTML-подписей Яндекс 360. Только стандартная библиотека."""
from __future__ import annotations

import argparse
import copy
import csv
import getpass
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import time
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DIRECTORY = "https://cloud-api.yandex.net/v1/directory/organizations/{org}/users"
SENDER = "https://api360.yandex.net/admin/v1/org/{org}/mail/users/{uid}/settings/sender_info"
COLUMNS = ["apply", "org_id", "user_id", "email", "display_name", "position", "signature_html"]
FIELDS = ("fromName", "defaultFrom", "signs", "signPosition")


class Error(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Не передавать OAuth-заголовок другому хосту.


class API:
    def __init__(self, token, timeout=60):
        self.token = token
        self.timeout = timeout
        self.opener = build_opener(NoRedirect())

    def request(self, method, url, data=None):
        request = Request(url, method=method, headers={
            "Authorization": "OAuth " + self.token,
            "Accept": "application/json", "Content-Type": "application/json",
            "User-Agent": "Y360-mass-signatures/1.0",
        }, data=None if data is None else json.dumps(data, ensure_ascii=False).encode())
        # POST не повторяем вслепую: сначала вызывающая функция сверит состояние.
        attempts = 4 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                with self.opener.open(request, timeout=self.timeout) as response:
                    result = json.loads(response.read().decode("utf-8"))
                if not isinstance(result, dict):
                    raise Error("API вернул JSON не в виде объекта.")
                return result
            except HTTPError as exc:
                code = exc.code
                retry_after = exc.headers.get("Retry-After", "")
                exc.close()
                if code in {429, 500, 502, 503, 504} and attempt + 1 < attempts:
                    delay = min(60, max(1, int(retry_after))) if retry_after.isdigit() else 2 ** (attempt + 1)
                    time.sleep(delay)
                    continue
                raise Error(f"HTTP {code}") from None
            except (URLError, TimeoutError, OSError):
                if attempt + 1 < attempts:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise Error("Нет достоверного ответа API: ошибка соединения.") from None
            except (ValueError, UnicodeError):
                raise Error("Нет достоверного ответа API: некорректный JSON.") from None

    def users(self, org):
        users, seen = [], set()
        offset, expected_total = 0, None
        while True:
            data = self.request("GET", DIRECTORY.format(org=org) + "?" + urlencode({"limit": 100, "offset": offset}))
            items, total = data.get("items"), data.get("total")
            if not isinstance(items, list) or type(total) is not int or total < 0:
                raise Error("Некорректный ответ списка пользователей.")
            if expected_total is not None and total != expected_total:
                raise Error("Число пользователей изменилось во время выгрузки. Повторите запуск.")
            expected_total = total
            if not items and offset < total:
                raise Error("Пустая страница до окончания выгрузки.")
            for user in items:
                if not isinstance(user, dict):
                    raise Error("Некорректная запись пользователя.")
                uid = str(user.get("id", ""))
                if not re.fullmatch(r"[0-9]+", uid) or uid in seen:
                    raise Error("Повторяющийся или некорректный ID пользователя.")
                seen.add(uid)
                users.append(user)
            offset += len(items)
            if offset >= total:
                if offset != total:
                    raise Error("Количество записей не совпало с total.")
                return users

    def get(self, org, uid):
        return sender_fields(self.request("GET", SENDER.format(org=org, uid=uid)))

    def set(self, org, uid, data):
        return self.request("POST", SENDER.format(org=org, uid=uid), data)


def sender_fields(data):
    if not isinstance(data, dict):
        raise Error("Некорректные настройки отправителя.")
    if not all(k in data for k in FIELDS):
        raise Error("API не вернул все поля настроек отправителя; запись отменена.")
    if not isinstance(data["fromName"], str) or not isinstance(data["defaultFrom"], str):
        raise Error("Некорректные fromName/defaultFrom.")
    if data["signPosition"] not in ("under", "bottom") or not isinstance(data["signs"], list):
        raise Error("Некорректные подписи или положение подписи.")
    for sign in data["signs"]:
        if not isinstance(sign, dict) or not isinstance(sign.get("text"), str):
            raise Error("Некорректная подпись в настройках.")
        if not isinstance(sign.get("emails"), list) or not all(isinstance(e, str) for e in sign["emails"]):
            raise Error("Некорректная привязка подписи к адресам.")
        if type(sign.get("isDefault")) is not bool or not isinstance(sign.get("lang"), str):
            raise Error("Некорректный язык или признак основной подписи.")
    return {key: copy.deepcopy(data[key]) for key in FIELDS}


def signature_file(path):
    if path.suffix.lower() == ".eml":
        message = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        part = message.get_body(preferencelist=("html", "plain"))
        if part is None:
            raise Error("В EML нет текстового тела письма.")
        text = part.get_content()
        if part.get_content_type() == "text/plain":
            text = "<div>" + html.escape(text).replace("\n", "<br>\n") + "</div>"
    else:
        text = path.read_text(encoding="utf-8-sig")
    validate_html(text)
    return text


def validate_html(text):
    if not text.strip():
        raise Error("Пустая подпись запрещена.")
    if re.search(r"(?:cid|file):", text, re.I):
        raise Error("Замените cid:/file: изображения в подписи на публичные HTTPS-ссылки.")


def csv_safe(value):
    text = str(value or "")
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else text


def durable_json(path, data, exclusive=False):
    # fsync до первого POST: backup должен существовать на диске.
    with path.open("x" if exclusive else "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def prepare(api, org, signature, directory):
    users = api.users(org)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    rows = []
    for user in users:
        name = user.get("name") or {}
        display = user.get("display_name") or " ".join(str(name.get(k) or "") for k in ("last", "first", "middle")).strip()
        active = not user.get("is_dismissed", False) and not user.get("is_robot", False) and user.get("is_enabled", True)
        rows.append(dict(zip(COLUMNS, ["1" if active else "0", org, str(user["id"]),
                    csv_safe(user.get("email") or user.get("default_email")), csv_safe(display),
                    csv_safe(user.get("position")), signature])))
    durable_json(directory / "manifest.json", {"org_id": org, "users": {r["user_id"]: r["email"] for r in rows}}, True)
    with (directory / "users.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)
    (directory / "signature.html").write_text(signature, encoding="utf-8")
    return len(rows)


def read_selection(directory, org):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("org_id") != org:
        raise Error("ORG_ID не совпадает с организацией выгрузки.")
    selected, seen = [], set()
    csv.field_size_limit(10_000_000)
    with (directory / "users.csv").open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter=";")
        if reader.fieldnames != COLUMNS:
            raise Error("Заголовок CSV изменён. Сохраните исходные столбцы и разделитель ';'.")
        for line, row in enumerate(reader, 2):
            if None in row or any(v is None for v in row.values()):
                raise Error(f"Строка {line}: неверное количество полей CSV.")
            uid = row["user_id"]
            if uid in seen or uid not in manifest["users"] or row["org_id"] != org:
                raise Error(f"Строка {line}: дублированный, изменённый или неизвестный ID.")
            if row["email"] != manifest["users"][uid]:
                raise Error(f"Строка {line}: email является справочным полем, его нельзя менять.")
            seen.add(uid)
            if row["apply"] not in ("0", "1"):
                raise Error(f"Строка {line}: apply должен быть 0 или 1.")
            if row["apply"] == "1":
                validate_html(row["signature_html"])
                selected.append(row)
    return selected


def desired_settings(before, signature, lang):
    result = sender_fields(before)
    address = result["defaultFrom"]
    if not address:
        raise Error("У пользователя нет defaultFrom; автоматическая привязка невозможна.")
    signs, match = [], None
    for sign in result["signs"]:
        if html_equivalent(sign["text"], signature) and sign["lang"] == lang:
            if match is None:
                match = sign
            else:
                match["emails"] = list(dict.fromkeys(match["emails"] + sign["emails"]))
            continue
        sign["isDefault"] = False
        sign["emails"] = [e for e in sign["emails"] if e.casefold() != address.casefold()]
        if sign["text"] != "" or sign["emails"]:
            signs.append(sign)
    if match is None:
        match = {"text": signature, "lang": lang, "emails": [], "isDefault": True}
    match["isDefault"] = True
    if address.casefold() not in {e.casefold() for e in match["emails"]}:
        match["emails"].append(address)
    signs.append(match)
    result["signs"] = signs
    result["signPosition"] = "under"
    return result


def image_source(value):
    """Узкий формат прокси изображений, наблюдаемый в ответе Яндекс Почты."""
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or url.netloc != "resize.yandex.net"
                or url.path != "/mailservice" or url.fragment):
            return value
        pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        params = dict(pairs)
        if (len(params) != len(pairs) or set(params) != {"url", "proxy", "key"}
                or params["proxy"] != "yes" or not params["key"]):
            return value
        original = urlsplit(params["url"])
        if original.scheme not in {"http", "https"} or not original.hostname or original.username or original.password:
            return value
        return params["url"]
    except ValueError:
        return value


class SignatureHTML(HTMLParser):
    """Сравниваем HTML-события, сохраняя текст, CSS, ссылки и атрибуты."""
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.events = []
        self.supported = True

    def handle_starttag(self, tag, attrs):
        # Не строим эквивалентность для неоднозначных или инородных конструкций.
        if len({k for k, _ in attrs}) != len(attrs) or tag in {"svg", "math", "script"}:
            self.supported = False
        attrs = [(key, image_source(value) if tag == "img" and key == "src" and value is not None else value)
                 for key, value in attrs]
        self.events.append(("start", tag, tuple(sorted(attrs))))

    def handle_startendtag(self, tag, attrs):
        if tag not in self.VOID:
            self.supported = False
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self.events.append(("end", tag))

    def handle_data(self, data):
        if self.events and self.events[-1][0] == "data":
            self.events[-1] = ("data", self.events[-1][1] + data)
        else:
            self.events.append(("data", data))

    def handle_comment(self, data):
        self.events.append(("comment", data))

    def handle_decl(self, decl):
        self.events.append(("decl", decl))

    def handle_pi(self, data):
        self.events.append(("pi", data))

    def unknown_decl(self, data):
        self.supported = False


def canonical_html(value):
    parser = SignatureHTML()
    try:
        parser.feed(value)
        parser.close()
        if parser.supported:
            return ("html", parser.events)
    except (ValueError, AssertionError):
        pass
    return ("literal", value)


def html_equivalent(left, right):
    return left == right or canonical_html(left) == canonical_html(right)


def equivalent(left, right):
    def canonical(data):
        data = sender_fields(data)
        data["signs"] = [s for s in data["signs"]
                         if s["text"] != "" or s["isDefault"] or s["emails"]]
        for sign in data["signs"]:
            sign["emails"] = sorted(sign["emails"])
            sign["text"] = canonical_html(sign["text"])
        data["signs"].sort(key=lambda s: json.dumps(s, sort_keys=True, ensure_ascii=False))
        return data
    return canonical(left) == canonical(right)


def append_event(path, event):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def settings_difference(actual, expected):
    """Структурная диагностика без ФИО, адресов и текста подписей."""
    def signs_summary(signs):
        return [{"text_length": len(s["text"]),
                 "text_sha256": hashlib.sha256(s["text"].encode()).hexdigest(),
                 "lang": s["lang"], "isDefault": s["isDefault"],
                 "emails_count": len(s["emails"])} for s in signs]
    changed = [key for key in FIELDS if not equivalent(
        {**expected, key: actual[key]}, expected)]
    result = {"changed_fields": changed}
    if "signPosition" in changed:
        result["signPosition"] = {"expected": expected["signPosition"], "actual": actual["signPosition"]}
    if "signs" in changed:
        result["expected_signs"] = signs_summary(expected["signs"])
        result["actual_signs"] = signs_summary(actual["signs"])
        result["matching_texts"] = []
        for index, expected_sign in enumerate(expected["signs"]):
            matches = [s for s in actual["signs"] if s["text"] == expected_sign["text"]]
            result["matching_texts"].append({
                "expected_index": index, "exact_text_matches": len(matches),
                "attributes_match": any(s["lang"] == expected_sign["lang"]
                    and s["isDefault"] == expected_sign["isDefault"]
                    and sorted(s["emails"]) == sorted(expected_sign["emails"]) for s in matches),
            })
    return result


def readback(api, org, uid, expected, delays=(0, 1, 3)):
    """Повторяем только GET: допускаем задержку видимости результата записи."""
    current, error = None, None
    for attempt, delay in enumerate(delays, 1):
        if delay:
            time.sleep(delay)
        try:
            current = api.get(org, uid)
            error = None
            if equivalent(current, expected):
                return current, None, attempt
        except Error as exc:
            error = str(exc)
    return current, error, len(delays)


def print_event(index, total, event):
    print(f"[{index}/{total}] user_id={event['user_id']}: {event['status']}", flush=True)
    details = {k: v for k, v in event.items() if k not in ("user_id", "status")}
    if details:
        print("Диагностика: " + json.dumps(details, ensure_ascii=False), flush=True)


def verify_plan(api, org, plans, report):
    """Проверка старой резервной копии. Этот путь никогда не вызывает POST."""
    all_verified = True
    for index, plan in enumerate(plans, 1):
        uid, before, after = plan["user_id"], plan["before"], plan["after"]
        current, error, reads = readback(api, org, uid, after)
        if current is not None:
            append_event(report.with_suffix(".state.jsonl"), {"user_id": uid, "current": current})
        event = {"user_id": uid, "status": "unknown", "read_attempts": reads}
        if error:
            event.update(reason="readback_error", read_error=error)
        elif current is not None and equivalent(current, after):
            event.update(status="verified", reason="matches_plan")
        elif current is not None:
            event.update(reason="matches_before" if equivalent(current, before) else "settings_differ",
                         difference=settings_difference(current, after))
        all_verified = all_verified and event["status"] == "verified"
        append_event(report, event)
        print_event(index, len(plans), event)
    print("Проверка завершена. POST-запросов: 0.")
    state_path = report.with_suffix(".state.jsonl")
    if state_path.exists():
        print(f"Снимок ответа API для локального разбора: {state_path.resolve()}")
    return 0 if all_verified else 2


def apply_plan(api, org, plans, report, delay=0.25):
    counts = {"verified": 0, "unchanged": 0, "failed": 0, "unknown": 0, "conflict": 0}
    for index, plan in enumerate(plans, 1):
        uid, before, after = plan["user_id"], plan["before"], plan["after"]
        event = {"user_id": uid}
        try:
            current = api.get(org, uid)
            if equivalent(current, after):
                status = "unchanged"
            elif not equivalent(current, before):
                status = "conflict"
                event.update(reason="changed_since_plan", difference=settings_difference(current, before))
            else:
                append_event(report, {"user_id": uid, "status": "attempting"})
                write_error = None
                try:
                    post_response = api.set(org, uid, after)
                    try:
                        post_state = sender_fields(post_response)
                        if not equivalent(post_state, after):
                            event["post_response_difference"] = settings_difference(post_state, after)
                    except Error:
                        event["post_response_schema"] = "unexpected"
                except Error as exc:
                    write_error = str(exc)
                    event["write_error"] = write_error
                # В том числе после timeout/5xx: ответ POST мог потеряться после записи.
                current, read_error, reads = readback(api, org, uid, after)
                event["read_attempts"] = reads
                if read_error:
                    status = "unknown"
                    event.update(reason="readback_error", read_error=read_error)
                elif equivalent(current, after):
                    status = "verified"
                else:
                    matches_before = equivalent(current, before)
                    status = "failed" if write_error and matches_before else "unknown"
                    event.update(reason="matches_before" if matches_before else "settings_differ",
                                 difference=settings_difference(current, after))
        except Error as exc:
            status = "failed"  # Ошибка чтения до POST, записи не было.
            event.update(reason="preflight_read_error", read_error=str(exc))
        event["status"] = status
        append_event(report, event)
        counts[status] += 1
        print_event(index, len(plans), event)
        if status in {"unknown", "failed", "conflict"}:
            print("Остановка. Проверьте отчёт и состояние пользователя перед повторным запуском.")
            break
        time.sleep(delay)
    print(json.dumps(counts, ensure_ascii=False))
    return 2 if any(counts[s] for s in ("failed", "unknown", "conflict")) else 0


def confirm(message):
    if not sys.stdin.isatty():
        raise Error("Требуется интерактивный терминал: подтверждение через pipe запрещено.")
    if input(message + "\nEnter — продолжить; любой текст — отменить: ") != "":
        raise Error("Отменено пользователем.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--signature", type=Path, help="HTML (UTF-8) или EML с подписью")
    source.add_argument("--resume", type=Path, help="Каталог существующей выгрузки")
    source.add_argument("--restore", type=Path, help="Файл backup_*.json для отката")
    source.add_argument("--verify", type=Path, help="Проверить backup_*.json только чтением, без POST")
    parser.add_argument("--org-id", default=os.environ.get("ORG_ID", ""))
    parser.add_argument("--output", type=Path, help="Новый каталог выгрузки")
    parser.add_argument("--lang", default="ru", choices=("ru", "en"))
    parser.add_argument("--dry-run", action="store_true", help="Чтение и подготовка плана, без POST")
    args = parser.parse_args(argv)
    try:
        backup = None
        backup_source = args.restore or args.verify
        if backup_source:
            backup = json.loads(backup_source.read_text(encoding="utf-8"))
            if args.verify and not args.org_id:
                args.org_id = str(backup["org_id"])
        org = args.org_id.strip()
        if not re.fullmatch(r"[0-9]+", org):
            raise Error("Задайте числовой --org-id или ORG_ID.")
        # Проверяем локальный файл до получения токена/обращения к API.
        signature = signature_file(args.signature) if args.signature else None
        if backup is not None:
            if backup.get("org_id") != org:
                raise Error("Организация в backup не совпадает с ORG_ID.")
            plans = [{"user_id": p["user_id"], "before": sender_fields(p["before"]),
                      "after": sender_fields(p["after"])} for p in backup["plans"]]
            ids = [p["user_id"] for p in plans]
            if len(set(ids)) != len(ids) or any(not isinstance(uid, str) or not re.fullmatch(r"[0-9]+", uid) for uid in ids):
                raise Error("Некорректные ID в резервной копии.")
        token = os.environ.get("OAUTH_TOKEN")
        if not token:
            if not sys.stdin.isatty():
                raise Error("Задайте OAUTH_TOKEN или запустите в интерактивном терминале.")
            token = getpass.getpass("OAuth-токен администратора (ввод скрыт): ").strip()
        if not token:
            raise Error("Токен не задан.")
        api = API(token)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
        if args.verify:
            report = args.verify.parent / f"verification_{stamp}.jsonl"
            print(f"Режим только чтения. Отчёт: {report.resolve()}")
            return verify_plan(api, org, plans, report)
        if args.restore:
            plans = [{"user_id": p["user_id"], "before": p["after"], "after": p["before"]} for p in plans]
            directory = args.restore.parent
            if not args.dry_run:
                confirm(f"Откат настроек из резервной копии: {len(plans)} пользователей, организация {org}.")
        else:
            directory = args.resume or args.output or Path("runs") / stamp
            if args.signature:
                count = prepare(api, org, signature, directory)
                print(f"Выгружено пользователей: {count}")
            print(f"CSV: {(directory / 'users.csv').resolve()}")
            confirm("Отредактируйте CSV и сохраните его. apply=1 — установить подпись; 0 или удаление строки — пропустить.\n"
                    "Редактировать можно apply и signature_html. Новая подпись станет основной; прежние сохранятся.\n"
                    + ("Режим dry-run: записи не будет." if args.dry_run else "После Enter начнётся установка подписей."))
            rows = read_selection(directory, org)
            # Весь CSV и все исходные настройки проверяем до первой записи.
            plans = []
            for row in rows:
                before = api.get(org, row["user_id"])
                plans.append({"user_id": row["user_id"], "before": before,
                              "after": desired_settings(before, row["signature_html"], args.lang)})
        if not plans:
            print("Нет выбранных пользователей. Изменений нет.")
            return 0
        backup_path = directory / f"backup_{stamp}.json"
        durable_json(backup_path, {"org_id": org, "plans": plans}, True)
        print(f"Резервная копия и план: {backup_path.resolve()}")
        if args.dry_run:
            print(f"Dry-run завершён: {len(plans)} пользователей, POST-запросов: 0.")
            return 0
        report = directory / f"results_{stamp}.jsonl"
        print(f"Отчёт: {report.resolve()}")
        return apply_plan(api, org, plans, report)
    except (Error, OSError, ValueError, KeyError, TypeError, csv.Error, EOFError) as exc:
        # Не печатаем содержимое API, CSV, токены и необработанные исключения.
        detail = str(exc) if isinstance(exc, Error) else f"Проверьте входные файлы и права доступа ({type(exc).__name__})."
        print("Ошибка: " + detail, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nПрервано. Если POST уже начался, проверьте состояние по отчёту перед повтором.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
