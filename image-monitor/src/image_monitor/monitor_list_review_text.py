"""Korean descriptions shared by the session and offline list reports."""

from image_monitor.monitor_list_review import public_list_review

_STAGE_TEXT = {
    "preflight": "목록 확인을 시작할 때 설정이나 작업 폴더를 확인하지 못했습니다.",
    "baseline_check": "기존 목록 기록과 다음 실행 가능 시간을 읽는 중에 멈췄습니다.",
    "cursor_check": "이전 기록에서 이번에 이어갈 페이지를 정하는 중에 멈췄습니다.",
    "browser_scan": "Chrome 목록 작업에서 최종 결과를 받는 중에 멈췄습니다.",
    "browser_close": "목록 확인에 사용한 Chrome의 종료 여부를 확인하지 못했습니다.",
    "watch_result": "목록 작업이 실패를 보고했습니다.",
    "receipt_check": "이번 목록 작업의 최종 결과를 저장된 실행 기록과 대조하지 못했습니다.",
    "scan_record": "목록 확인 결과와 저장된 기록이 일치하는지 확인하지 못했습니다.",
    "route_check": "방문한 페이지가 이전 기록에서 허용한 경로와 일치하는지 확인하지 못했습니다.",
    "transport_check": "방문한 목록 페이지의 응답이나 이동 순서를 확인하지 못했습니다.",
    "planner_check": "저장된 목록으로 탐색 과정을 다시 계산한 결과를 확인하지 못했습니다.",
    "candidate_check": "목록에서 확인한 후보와 대기열의 후보를 대조하지 못했습니다.",
    "partial_check": "부분 확인한 목록을 다음 작업에 사용할 근거가 부족합니다.",
    "queue_check": "목록 확인 후 대기열과 실행 상태를 읽는 중에 멈췄습니다.",
    "stored_scan": "저장된 마지막 목록 기록에서 확인한 내용입니다.",
}


_INSPECTION_REASON_TEXT = {
    "outside_scan_window": "목록 관찰 시각이 이 주기에 허용한 시간 범위를 벗어났습니다.",
    "before_dom_url_invalid": "목록 내용을 읽기 전에 페이지 주소를 검증하지 못했습니다.",
    "before_dom_url_mismatch": "목록 내용을 읽기 전의 페이지 주소가 요청한 목록과 달랐습니다.",
    "after_dom_url_invalid": "목록 내용을 읽은 후의 페이지 주소를 검증하지 못했습니다.",
    "after_dom_url_mismatch": "목록 내용을 읽은 후의 페이지 주소가 요청한 목록과 달랐습니다.",
    "dom_evaluation_failed": "브라우저에서 목록 내용을 읽는 작업이 실패했습니다.",
    "dom_budget_exceeded": "브라우저가 제한 시간 안에 목록 내용을 반환하지 못했습니다.",
    "snapshot_shape_invalid": "브라우저에서 받은 목록 자료의 구조를 확인하지 못했습니다.",
    "snapshot_url_invalid": "목록 자료에 기록된 페이지 주소를 검증하지 못했습니다.",
    "snapshot_url_mismatch": "목록 자료의 페이지 주소가 요청한 목록과 달랐습니다.",
    "bounded_text_invalid": "목록 자료의 텍스트가 허용한 형식이나 길이를 벗어났습니다.",
    "count_invalid": "목록에서 센 항목 수를 검증하지 못했습니다.",
    "selected_count_invalid": "관찰 대상으로 선택한 목록 수를 검증하지 못했습니다.",
    "row_link_limit": "목록 행의 링크 수가 확인할 수 있는 범위를 벗어났습니다.",
    "row_evidence_invalid": "목록 행에서 읽은 자료를 검증하지 못했습니다.",
    "pagination_invalid": "페이지 이동 링크에서 읽은 자료를 검증하지 못했습니다.",
    "row_limit": "목록의 행 수가 확인할 수 있는 범위를 벗어났습니다.",
    "pagination_limit": "페이지 이동 링크 수가 확인할 수 있는 범위를 벗어났습니다.",
    "inventory_mismatch": "목록에서 센 항목 수와 실제로 읽은 항목 수가 달랐습니다.",
    "parse_failed": "브라우저에서 받은 목록 자료를 해석하지 못했습니다.",
    "document_replaced": "목록을 확인하는 도중 페이지 문서가 바뀌었습니다.",
    "same_url_document_replaced": "목록을 확인하는 도중 같은 주소의 문서가 교체됐습니다.",
}


_ROW_GROUP_LABELS = {
    "pinned": "공지 행",
    "ad": "광고 행",
    "survey": "설문 행",
    "ambiguous_row_fields": "필드가 불명확한 행",
    "other_excluded": "기타 제외 행",
}


def describe_date_cells(page):
    """Describe counts from a publicly projected page."""
    cells = page.get("date_cells")
    if not cells:
        return page
    counts = page.get("date_cell_mismatches", {})
    notes = []
    for kind, text in (
        ("missing", "날짜 칸이 없습니다."),
        ("multiple", "날짜 칸이 둘 이상 있습니다."),
    ):
        groups = [
            f"{label} {counts[role][kind]}개"
            for role, label in _ROW_GROUP_LABELS.items()
            if kind in counts.get(role, {})
        ]
        if groups:
            notes.append(f"{', '.join(groups)}에 {text}")
    if cells.get("table_check") == "differs_from_rows":
        notes.append(
            f"목록 표에서 센 날짜 칸은 {cells['table_cell_total']}개이고 "
            f"각 행에서 센 합계는 {cells['row_cell_total']}개입니다."
        )
    if not notes:
        return page
    return page | {"date_observation_ko": " ".join(notes)}


def describe_list_review(value):
    review = public_list_review(value)
    if not review:
        return None
    review["stage_ko"] = _STAGE_TEXT[review["stage"]]
    if "pages" in review:
        review["pages"] = [describe_date_cells(page) for page in review["pages"]]
    numbers = [
        page["page"]
        for page in review.get("pages", [])
        if page.get("page") is not None and page.get("layout_status") == "unverified"
    ]
    if "failed_page" in review:
        checked = "·".join(str(n) for n in review["snapshot_page_numbers"])
        before = f"{checked}쪽의 목록을 읽었습니다. " if checked else ""
        review["observation_ko"] = (
            f"{before}{review['failed_page']}쪽은 HTTP {review['http_status']} 응답을 받은 뒤 "
            "목록 관찰을 마치지 못했습니다."
        )
        failure = review.get("inspection_failure")
        if failure:
            review["inspection_reason_ko"] = _INSPECTION_REASON_TEXT[failure["reason"]]
    elif numbers:
        pages = "·".join(str(number) for number in numbers)
        review["observation_ko"] = f"{pages}쪽의 목록 구조를 확인하지 못했습니다."
        for page in review.get("pages", []):
            if page.get("profile_issue") != "row_title_link_count":
                continue
            groups = {"ordinary": "일반 글", **_ROW_GROUP_LABELS}
            counts = page.get("title_link_mismatches", {})
            if not counts:
                review["observation_ko"] += (
                    f" {page['page']}쪽에서 제목 링크를 한 개로 확인하지 못했습니다."
                )
            for kind, label in (("missing", "없습니다"), ("multiple", "둘 이상입니다")):
                affected = [
                    f"{name} {counts[role][kind]}건"
                    for role, name in groups.items()
                    if kind in counts.get(role, {})
                ]
                if affected:
                    review["observation_ko"] += (
                        f" {page['page']}쪽의 {', '.join(affected)}에서 제목 링크가 {label}."
                    )
    elif review.get("transport") == "http_error" and "http_status" in review:
        review["observation_ko"] = f"목록 요청에서 HTTP {review['http_status']} 응답을 받았습니다."
    if order := review.get("order_check"):
        location = f"{order['page']}쪽"
        review["observation_ko"] = {
            "duplicate_on_page": f"{location} 안에서 같은 글번호가 반복됐습니다.",
            "increase_on_page": f"{location} 안에서 글번호의 내림차순이 깨졌습니다.",
            "increase_across_pages": (
                f"{location}의 새 글번호가 앞쪽의 마지막 새 글번호보다 컸습니다."
            ),
        }[order["issue"]]
        if "adjacent_increases" in order:
            review["observation_ko"] += (
                f" 바로 뒤 글의 번호가 더 큰 곳이 {order['adjacent_increases']}곳입니다."
            )
        if discovery := review.get("order_page_discovery"):
            review["observation_ko"] += (
                f" 이 쪽에서 후보 {discovery['eligible']}건의 신원을 확인했고 "
                f"그중 {discovery['new']}건을 새로 등록했습니다."
            )
    return review
