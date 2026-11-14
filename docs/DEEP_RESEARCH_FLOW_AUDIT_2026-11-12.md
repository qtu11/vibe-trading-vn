# Audit sâu luồng nghiên cứu chuyên sâu: backend + giao diện (2026-11-12)

Tài liệu này ghi lại chẩn đoán và các sửa đổi đã áp dụng cho luồng
`nghiên cứu phân tích TCB trên sàn HOSE, xuất file báo cáo docx`.

Mọi con số dưới đây đo từ **run thật** `swarm-20261112-151645-ec92fa81`
(`~/.vibe-trading/swarm/runs/`), không phải ước lượng.

---

## 1. Bức tranh tổng thể

Yêu cầu đi qua 3 tầng:

| Tầng | Thành phần | Vai trò |
|---|---|---|
| Agent cha | `agent/src/agent/loop.py` | Chặn request, gọi `run_swarm`, rồi mới tổng hợp và xuất DOCX |
| Đội nghiên cứu | `agent/src/swarm/runtime.py` + `worker.py` | 4 vai chạy **tuần tự**: sources → analysis → critique → editing |
| Giao diện | `frontend/src/lib/swarmStatus.ts` + `SwarmStatusCard.tsx` | Dựng card tiến trình từ sự kiện SSE |

Cả ba tầng đều có lỗi riêng. Người dùng chỉ thấy phần giao diện, nên triệu
chứng "lập kế hoạch rồi làm gì lâu vậy" che giấu cả lỗi tốc độ ở backend.

---

## 2. Backend: đo từ run thật

### 2.1 Phân bố thời gian của vai `source_analyst`

Từ `events.jsonl` của run thật (4m54s quan sát đầu tiên, 46 lượt tool, 18 lượt LLM):

```
accounted = tool 40.5s + llm 246.2s = 286.7s / 293.8s wall
```

- **LLM chiếm 84%**, công cụ chỉ 14%.
- Mô hình độ trễ: `≈ 5s cố định + prefill chưa cache / 5000 tok/s + output / 150 tok/s`.
- Input token tăng **đơn điệu** 7.788 → 83.999 (18 lượt) vì mỗi lượt gửi lại
  toàn bộ hội thoại.

### 2.2 Lỗi 1 — nén context lặp, phá cache của provider (nguyên nhân chính)

`WorkerContext.compact` nén **đúng tại ngưỡng** `micro_at = 83.120 token`:

```python
target = min(budget.micro_at, budget.total)
for message in messages:
    if self.tokens(messages, tools) <= target:
        break
```

Hệ quả: lượt kế tiếp lại vượt ngưỡng → nén lại → **sửa lại tiền tố hội thoại**
→ provider mất cache tiền tố → lượt sau phải prefill lại toàn bộ ~84K token.

Đo trực tiếp trên run thật:

```
iter 15  **OFFLOAD 2 msgs / 10,586 chars   -> LLM kế tiếp 37.9s
iter 16  **OFFLOAD 7 msgs / 21,710 chars   -> LLM kế tiếp 20.9s
iter 18  **OFFLOAD 3 msgs / 21,845 chars   -> LLM kế tiếp 20.6s
iter 19  **OFFLOAD 1 msg  /  9,395 chars   -> LLM kế tiếp 35.0s
iter 21  **OFFLOAD 2 msgs / 16,094 chars   -> LLM kế tiếp 46.8s
iter 22  **OFFLOAD 2 msgs / 10,971 chars   -> LLM kế tiếp 36.6s
```

Toàn run (3 vai, 3.152 sự kiện) có **25 lần offload**, rải ở các vòng
`15,16,18,19,21,22,23,25` (vai 1), `7,9,11,12,14,15,16,17,18` (vai 2),
`7,8,9,17,18` (vai 3) — tức **nén xen kẽ mỗi 1–2 vòng**. Riêng đoạn
`t+207s → t+464s` của vai 1, các lượt LLM sau offload tốn ~209s so với ~80s
nếu không nén: **~130s (~28% thời gian của vai) chỉ để prefill lại**.

Vòng lặp thứ hai: khi model đọc lại phần vừa bị nén, kết quả đọc lại (7.000
char) lại bị nén ở lượt kế tiếp → `offload → đọc lại → offload` (đúng mẫu
mà reviewer đã timeout trong run hôm trước: nó liên tục đọc file
`context-results`).

**Đã sửa** (`agent/src/swarm/context.py`):
- `COMPACT_HEADROOM = 0.6`: một lượt nén phải đưa prompt xuống **60% ngưỡng**,
  nên phải mất ~13 lượt tăng trước lượt nén kế tiếp, thay vì 1–2 lượt.
- Marker riêng cho kết quả `read_file` (`[Worker context file saved: ...]`):
  nói rõ "đã đọc rồi, chỉ đọc lại nếu phân tích còn cần", **không** mời đọc
  lại → chặn vòng lặp.

### 2.3 Lỗi 2 — prompt tự mâu thuẫn với bộ công cụ của preset

`deep_research_review` là preset **duy nhất** không có `bash` (32 preset còn
lại đều có), nhưng vẫn được cấp `write_file`. `build_worker_prompt` xét
`has_code_tools = {write_file, bash, edit_file} & tools` nên áp dụng khối
"Phase 2 — Execute: viết 1 script Python rồi chạy `bash python script.py`" và
"Phase 3 — **MUST** call `write_file` với path `report.md`".

Hậu quả quan trọng tự hiện trong run thật: `source_analyst` gọi `write_file`
3 lần (tạo report.md mà preset cấm) và **gọi `bash` 1 lần** (không có quyền →
lãng phí 1 lượt). Ngoài ra preset yêu cầu "Do not export" nhưng prompt chung
lại bắt viết report.md.

**Đã sửa** (`agent/src/swarm/worker.py`): tách `has_script_runtime = "bash" in tools`.
Vai có `bash` giữ nguyên khối cũ; vai chỉ có `write_file` nhận khối riêng
("no shell in this role", không bắt viết report.md); vai không có công cụ file
giữ nguyên. Đồng thời `budget_rule` được siết: *"gửi mọi lệnh gọi độc lập
trong MỘT lượt; không lặp lại lệnh gọi có tham số giống nhau"* — trên run thật
`source_analyst` gọi `get_stock_profile` **7 lần** cho cùng một mã và
`read_url` 14 lần.

### 2.4 Lỗi 3 — vai chết vì **vượt cửa sổ ngữ cảnh**, không phải hết giờ (nguyên nhân gốc của run hôm nay)

Run thật hôm nay không chết vì timeout. Sự kiện cuối của `critical_reviewer`:

```
worker_token_limit {"tokens": 104887}
task_failed {"input_tokens": 1869634, "output_tokens": 75086, ...}
```

`worker.py` kiểm tra kích thước prompt **trước** khi gọi model và trả
`token_limit` (chết) nếu vượt `budget.total` = 102.400 token (cửa sổ 128K ×
0,8). Reviewer đã dồn 21 lượt bằng chứng rồi chết ở 104.887 token — **mất
trắng toàn bộ vai chỉ vì một phép so sánh kích thước**, và cả review fail theo.

Vì sao nó vượt? Vì nén context lặp (mục 2.2): nén đúng tại ngưỡng 83.120 nên
chỉ gỡ được ~2.500 token mỗi lượt, trong khi một lượt có thể thêm 8–20K token
(đọc 5 file nguồn × 7.000 ký tự). Trạng thái "kết quả mới nhất được bảo vệ
khỏi bị nén" (`pending`) cũng chặn việc gỡ đúng thứ cần gỡ.

**Đã sửa** (`agent/src/swarm/context.py`, `agent/src/swarm/worker.py`):
- Cơ cứu hộ tục: khi prompt vượt giới hạn cứng, worker nén mạnh xuống 50%
  giới hạn **trước khi** bỏ cuộc, và lần này được phép gỡ cả kết quả "đang
  chờ" (vì phương án còn lại là mất trắng cả vai).
- Bộ đo token tự co theo phần vừa gỡ (đo theo mốc provider), nên một lượt nén
  mạnh đủ đưa 104.887 → dưới 102.400 và vai tiếp tục chạy.
- Sự kiện `worker_context_emergency_compaction` được phát ra để còn dấu vết.

### 2.5 Lỗi 4 — parent chờ ít hơn ngân sách thật của đội (đã sửa ở vòng trước)

Preset cần `1200+1200+1800+1800 + 4×60 = 6240s`, nhưng parent chỉ mở 3 cửa sổ
chờ × 1800s = 5400s → có thể hủy một run vẫn còn hợp lệ. Nay
`review_wait_windows()` tính từ chính preset: **4 cửa sổ = 7200s**.

### 2.6 Lỗi 5 — worker có thể timeout giữa chừng (đã sửa ở vòng trước)

`critical_reviewer`/`research_editor` nâng 900s → 1800s; worker theo dõi đồng
hồ thực, nhắc gom bằng chứng ở 70%, tắt công cụ ở mốc giữ 180s cuối, và hai
mốc nay độc lập (trước đây mốc 70% chặn mất mốc cuối).

### 2.7 Lỗi 7 — khối shared-observations nuốt hơn nửa ngân sách của mọi vai sau

Chạy thật thứ hai (sau vòng sửa đầu) để `domain_analyst` chết với
`worker_token_limit {"tokens": 103648}`. Phân rã system prompt của vai đó:

```
## Role                              0
## Available Skills              1.231
## Market Data Tool Policy      1.231
## Data Citation Discipline      1.648
## Upstream Context              2.735
## (vai trò của preset)          3.308 .. 19.360
## Execution Rules              19.360
## Current Date                 20.335
## Collected tool observations 20.405 .. 134.891   <-- 114.486 ký tự (~66K token provider)
```

Khối "Collected tool observations" là JSON thô của **97 receipt**, mỗi receipt
lặp lại đường dẫn tuyệt đối, 2 sha256, và bản ghi nguồn đầy đủ:

| Thành phần | Kích thước | Tỉ lệ |
|---|---|---|
| `source_documents` | 82.978 | 48% |
| `sources` | 41.531 | 24% |
| `parts` (đường dẫn) | 21.624 | 12% |
| `call_id` / `sha256` / id | 25.000 | 15% |

**Đã sửa** (`agent/src/swarm/observations.py`): khối prompt được làm gọn và khử
trùng lặp — mỗi nguồn và mỗi tài liệu chỉ xuất hiện **một lần**, chỉ giữ
trường cần để trích dẫn/đọc, bỏ sha256 và đường dẫn trùng, và đường dẫn
chuyển sang **tương đối** với workspace (read_file nhận đường dẫn tương đối
theo `run_dir`).

Đo trên chính 97 receipt đó: **188.270 → 85.512 ký tự (-55%)**, và trong luồng
thật còn nhỏ hơn nữa vì đường dẫn được rút gọn. Sổ receipt đầy đủ vẫn được
giữ cho ledger.

### 2.8 Lỗi 8 — provider đếm gấp đôi ước lượng cục bộ

Trong cùng run: provider báo **95.582 token** cho prompt mà heuristic
`chars/4` ước lượng **44.504** → tỉ lệ **2,15×**. Ngân sách cứng 102.400
được so với **số provider**, nhưng phần *tăng thêm* mỗi lượt lại được ước
lượng bằng heuristic → worker luôn nghĩ mình còn dư chỗ cho tới khi đã vượt.

**Đã sửa** (`agent/src/agent/context_budget.py`): `ContextMeter` học tỉ lệ
provider/heuristic từ lần dùng thật và nhân phần tăng thêm với tỉ lệ đó
(kẹp trong `[1, 3]`). Cố tình **chỉ bật cho swarm worker** (`learn_ratio=True`):
agent chính dùng thang nén 3 tầp đã hiệu chuẩn theo ước lượng phẳng, đổi nó
sẽ làm lệch hành vi đã ổn định.

### 2.9 Lỗi 9 — cơ cứu hộ tục không gỡ được gì

Ở run thứ hai, cơ cứu hộ tục **không chạy**: cả **78/78** kết quả tool của
`domain_analyst` đều dưới 1.000 ký tự, mà ngưỡng bỏ qua của lượt nén bình
thường là 1.000 ký tự → không có gì để gỡ. Thêm nữa marker đầy đủ (~500 ký
tự) dài hơn chính kết quả nhỏ, nên gỡ nó cũng không giải phóng được byte nào.

**Đã sửa**: lượt cứu vãn dùng ngưỡng 200 ký tự và marker ngắn
(`[Worker context result moved: …]`), nên mọi kết quả nhỏ đều gỡ được và mỗi
lần gỡ thật sự giải phóng byte.

### 2.10 Cái **không** phải nút thắt (đã đo để loại trừ)

| Giả thuyết | Kết quả đo |
|---|---|
| Ghi `grounding_evidence.json` mỗi 5s | 1.9MB / 2.116 bản ghi, `json.dumps` 17ms → **~40ms/lần**, không đáng kể |
| `reconcile_run` đọc O(n) `events.jsonl` | Đọc lại toàn bộ file mỗi 5s: vài MB/lần — đáng kể về I/O nhưng không giải thích độ trễ LLM |
| Ghi lười đo được | Đo để loại trừ |
|---|---|
| Thread pool agent 4 slot bị chiếm | Đúng (1 slot trong 4 suốt 2h) — ảnh hưởng chat song song, không phải nguyên nhân chậm của chính lượt chạy |
| Khối "Available Skills" của worker | Vai **không** khai báo `skills:` nhận mô tả **toàn bộ** skill (`_filter_skill_descriptions` trả `loader.get_descriptions()` khi danh sách rỗng) — 22.781 ký tự system prompt cho một vai chỉ viết "Analyze." Trong preset review có khai báo 6 skill nên chỉ mất 1.206 ký tự. **Chưa sửa** (ngoài phạm vi, và có thể là chủ ý để vai gọi `load_skill` cho bất kỳ skill nào) — nhưng mọi preset mới không khai báo `skills:` sẽ trả giá này. |

Kết luận: **nguyên nhân chậm là số lượt LLM × chi phí prefill lại do nén lặp**,
không phải I/O.

---

## 3. Kiểm chứng A/B trên chính dữ liệu của run đã fail

Transcript thật của `critical_reviewer` được lưu tại
`artifacts/critical_reviewer/critique/messages.json` (78 tin nhắn, 54 kết quả
tool, 21 lượt model). Script replay dựng lại đúng prompt mỗi lượt (khôi phục
12 tin nhắn đã bị nén từ `context-results/`) và chạy lại cơ chế nén **cũ** và
**mới** trên cùng dữ liệu đó.

### 3.1 Đường cong prompt thật

```
iter  0  provider=76.728 token   heuristic=39.132
iter  5  provider=90.566 token   heuristic=46.459
iter  9  provider=86.062 token   heuristic=41.240
iter 20  provider=97.165 token   heuristic=45.863
```

Hai kết luận quan trọng:

1. **Provider đếm gần gấp đôi heuristic nội bộ** (76.728 token thật so với
   39.132 ước lượng `chars/4`). Ngân sách cứng 102.400 được so với **số
   provider**, trong khi phần lớn cơ chế vẫn dùng heuristic → ngưỡng thực
   tế thấp hơn nhiều so với nhìn.
2. **Reviewer khởi đầu đã ở 76.728 token** (ngữ cảnh upstream từ
   `source_analyst` + `domain_analyst` rất lớn) — chỉ còn ~25K token để làm
   việc, trong khi ngưỡng nén nằm ở 83.120.

### 3.2 Tái hiện đúng cái chết, và cơ cứu hộ tục

```
last model call reported      : 97.165 input tokens
prompt after the final tools  : 104.887 estimated tokens
hard limit                    : 102.400 tokens
shipped behaviour             : DIES (token_limit -> whole review fails)
emergency compaction          : 12 message(s) offloaded
prompt after rescue           : 88.706 estimated tokens
new behaviour                 : survives and continues the review
```

Con số **104.887** khớp **từng chữ số** với sự kiện `worker_token_limit` của
run thật → replay là đúng. Với cơ cứu hộ tục, cùng trạng thái đó được hạ về
88.706 token và **vai reviewer sống sót**, nên cả review không sập.

### 3.3 Xác minh end-to-end: run thứ 3 hoàn tất cả 4 vai

Sau khi sửa 3 nguyên nhân ở mục 2.7–2.9, yêu cầu TCB được chạy lại trên
server đã restart (code mới) và bản build frontend mới:

```
run     : swarm-20261113-004002-6151a0a4   terminal=True
elapsed : 3081s (51.3 min)

agent                status  iters  tools  offload  emergency  peak_in     total_in
source_analyst       done      26     81       3         0     81,293    1,408,861
domain_analyst       done      28    163      12         1     99,367    2,265,366
critical_reviewer    done      22     45       4         0     82,721    1,556,345
research_editor      done      19     78       5         0    100,974    1,574,474

run status: completed
  task sources    completed  iters=26 tool_calls=29
  task analysis   completed  iters=28 tool_calls=100
  task critique   completed  iters=22 tool_calls=30
  task editing    completed  iters=19 tool_calls=25
```

So sánh với hai run trước:

| | Run 1 (gốc) | Run 2 (sửa vòng 1) | Run 3 (sửa vòng 2) |
|---|---|---|---|
| `critical_reviewer` | **chết** 104.887 token | **chết** (không tới) | **xong**, 22 lượt / 45 tool |
| `domain_analyst` | xong (30 lượt, đạt trần) | **chết** 103.648 token | **xong**, 28 lượt / 163 tool |
| `research_editor` | chưa tới | chưa tới | **xong**, 19 lượt |
| Khối shared-observations | 114.486 ký tự | 114.486 ký tự | **67.775 ký tự** |
| Lượt cứu hộ tục | không có | không chạy (không gỡ được gì) | **chạy 1 lần, vai sống sót** |

Vai `critical_reviewer` ở run 1 làm được 11 lượt đọc rồi chết; ở run 3 nó làm
**45 lượt** và hoàn thành. `domain_analyst` chạm trần 30 lượt ở run 1 và 28
lượt ở run 3 nhưng lượt nào cũng có bằng chứng thật.

### 3.4 Bước cha: hai lỗi nữa, đo được từ receipt thật

Run thứ 3 đã qua cả 4 vai nhưng cha fail ở bước xuất file. Receipt mà cha
nhận được (lưu tại `tool-results/1f78babf29…/result.json`) cho thấy nguyên nhân:

```
run_swarm result: 214.102 ký tự
   final_report      31.146   (báo cáo của vai editor)
   tasks             87.359   (trong đó lặp lại nguyên văn final_report)
   _sources          16.518   (danh sách nguồn để trích dẫn)
   source_documents  43.740   (mọi đường dẫn tuyệt đối)
   evidence_parts    34.680   (mọi đường dẫn tuyệt đối)
```

1. **`SCHEMA_VALIDATION_FAILED`**: `valuation_scenarios.rows.*.target_price:
   Input should be a valid string (x3)` — model truyền **số** cho ô hiển thị.
   Mỗi lần sửa tốn trọn một lượt LLM (~86K token input); cha đã dùng hết
   **50 lượt** rồi hết ngân sách, và lượt cuối không kịp trích dẫn nguồn →
   `SOURCE_CITATIONS_REQUIRED`.
   **Đã sửa**: schema chấp nhận số ở ô hiển thị (chuyển thành chuỗi hiển
   thị của chính số đó, không bịa đơn vị hay làm tròn) và mô tả tool nói rõ
   điều đó.

2. **Danh sách nguồn nằm cuối receipt** → cha phải đọc ~20 phần mới tới,
   trong khi phần đầu là báo cáo và các task summary. Cha đọc được 2 phần.
   **Đã sửa**: receipt dẫn đầu bằng `final_report` + `_sources`, bỏ bản lặp
   của báo cáo editor, và đưa đường dẫn bằng **tương đối** với run dir của
   cha (read_file tự phân giải theo `run_dir`).
   Đo trên payload thật: **214.102 → 165.931 ký tự (78%)**, và phần cha cần
   nằm ngay đầu.

### 3.4 Bước cha: vòng lặp sửa export — nguyên nhân cơ học

Ba lượt chạy liên tiếp cho thấy cùng một mẫu: swarm hoàn tất cả 4 vai, cha
vẫn hết 80 lượt trong vòng sửa export. Lỗi đo được từ `tool-results` của
từng lượt chạy:

| Lỗi (nguyên văn) | Vì sao tốn lượt |
|---|---|
| `SCHEMA_VALIDATION_FAILED: Hàng 'Tổng thu nhập hoạt động (TOI)' cần chứng cứ cho từng ô` | Hàng đã nêu nguồn ở cấp hàng nhưng thiếu `cell_evidence` cho từng ô → cả báo cáo bị từ chối |
| `SCHEMA_VALIDATION_FAILED: ... target_price: Input should be a valid string (x3)` | Model truyền **số** cho ô chuỗi → mỗi lần sửa tốn một lượt LLM |
| `EVIDENCE_VALIDATION_FAILED: Số liệu trong văn bản không có trong nguồn đã thu thập: overview (45.200)` | Lỗi gọi tên số sai **nhưng không cho biết nguồn có những số nào** → model đoán và sửa từng con số |
| `EVIDENCE_VALIDATION_FAILED: URL không khớp nội dung nguồn đã thu thập: S1` | Model gán sai nguồn cho một câu chữ |
| `SOURCE_READ_INCOMPLETE: Read the remaining source chunks or omit the incomplete source` | Lỗi chỉ đưa URL, model phải tự map URL → source_id |

**Đã sửa** (`agent/src/reporting/`):

1. Số ở ô hiển thị được nhận và chuyển thành chuỗi hiển thị của chính số đó
   (không bịa đơn vị, không làm tròn) — mô tả tool cũng nói rõ.
2. Hàng bảng thiếu `cell_evidence` được **điền bằng attribution cấp hàng** mà
   hàng đó đã khai báo. Validator vẫn đối chiếu số của **từng ô** với nguồn
   đó, nên số không có trong nguồn vẫn bị chặn — chỉ là lỗi *shape* biến mất.
3. Lỗi bằng chứng **mang kèm số thực có trong từng nguồn** (`collected_sources[].numbers`),
   nên một vòng sửa đủ đặt mọi con số thay vì mười vòng.
4. Payload lỗi **không gửi lại cả báo cáo** cha vừa gửi (chỉ khi server thật sự
   chuẩn hoá mới trả `accepted_report`) — bản sao 20–40K ký tự mỗi lần fail là
   thứ làm đầy context của cha và mất trạng thái.
5. Lỗi "nguồn chưa đọc hết" ghi rõ **source_id** cần bỏ.

Không có bước nào trong số này nới lỏng cổng bằng chứng: số không có trong
nguồn vẫn bị từ chối, nguồn chưa đọc hết vẫn bị chặn, `verified` vẫn không
được tự gán.

### 3.5 Kết quả các lượt chạy thật

| Lượt chạy | Swarm (4 vai) | Thời gian swarm | Bước cha |
|---|---|---|---|
| 1 (gốc) | critique **chết** 104.887 token | 39 phút | chưa tới |
| 2 | analysis **chết** 103.648 token | 19 phút | chưa tới |
| 3 | **4/4 xong** | 46 phút | hết lượt: số cho ô chuỗi |
| 4 | **4/4 xong** | 51 phút | hết lượt: đọc receipt theo phần |
| 5 | **4/4 xong** | 46 phút | hết lượt (50): đọc receipt theo phần |
| 6 | editing **chết** `token_limit` | 50 phút | — |
| 7 | **4/4 xong** | 38 phút | hết lượt (80): lỗi bằng chứng |
| 8 | **4/4 xong** | 38 phút | hết lượt (80): lỗi bằng chứng |
| 9 | **4/4 xong** | 49 phút | đang chạy |

Sau các sửa, swarm **ổn định**: 4/4 ở các lượt 3, 4, 5, 7, 8, 9; vai
`critical_reviewer` (chết ở lượt 1) hoàn thành với 7–22 lượt; vai
`research_editor` (chết ở lượt 6) nén **3 lần** thay vì 14; không còn lượt cứu
vãn nào phải kích hoạt.

### 3.4b Ba lỗi cuối, tìm thấy từ payload lỗi thật của lượt chạy thứ 9

Lượt chạy thứ 9 (104 công cụ, 11 lỗi, 83 phút) hỏng vì một URL không khớp
nguồn nào:

```
"url": "https://techcombank.com/content/dam/techcombank/public-site/documents/
        eng-3q26-press-release.pdf</｜DSML｜"
```

Ba lỗi đứng sau đó, đều tái hiện được từ dữ liệu đã ghi:

**1. Parser tool-call chỉ hiểu thanh 2 (`｜｜`), model dùng thanh 1 (`｜`).**
`_DSML_BAR` chỉ chấp nhận `\|\|` và `｜｜`. Khi model viết thẻ một thanh:
lệnh gọi công cụ **không được nhận diện**, và thẻ đóng còn sót lọt vào
**giá trị tham số** → URL của nguồn bị nhiễn markup → cổng bằng chứng không
tìm thấy nguồn nào khớp → vòng sửa lặp. Nay chấp nhận cả hai dạng, và mọi
thẻ tool-call còn sót trong tham số đều bị gỡ (markup không bao giờ là dữ liệu).

**2. Vòng lặp sửa xoay mã lỗi nên thoát khỏi ngân sách sửa.**
Ngân sách đếm theo (công cụ, mã lỗi), và `SOURCE_READ_INCOMPLETE` — mã lỗi
hay gặp nhất — **không được tính** vào ngân sách nào cả. Lượt chạy thứ 9 gọi
export 6 lần với 3 mã lỗi khác nhau, không mã nào chạm ngưỡng → lặp tới trần
lượt. Nay sửa cũng có **ngân sách theo công cụ** (6 lần) và mã
`SOURCE_READ_INCOMPLETE` đã vào danh sách lỗi sửa được.

**3. Payload lỗi gửi lại nguyên bản báo cáo cha vừa gửi** (20–40K ký tự mỗi
lần) → context cha đầy bằng bản sao của chính nó → mất trạng thái, lặp lại
lỗi cũ. Nay chỉ trả `accepted_report` khi server thật sự đã chuẩn hoá.

Cùng loại: các prompt/hint còn hứa hẹn field `accepted_report` không còn tồn
tại → đã sửa cho khớp với thực tế.

### 3.4c Rà lại quy trình: bản đồ luồng và thời gian từng khâu

Đo trên các run thật (không phải ước lượng):

| Khâu | Thời gian | Ai quyết định | Trạng thái sau sửa |
|---|---|---|---|
| 1. Nhận yêu cầu → định tuyến sang review | < 1s | `requires_research_review` | ổn định |
| 2. Parent gọi `run_swarm`, chờ swarm | 38–51 phút | 4 vai tuần tự, ngân sách 6.240s | ổn định (6/6 run gần nhất 4/4) |
| 3. Parent đọc receipt của đội | 5–10 phút | ~10 lượt đọc, từng phần 10K ký tự | đã rút 214K → 94K ký tự |
| 4. Parent tự thu bằng chứng (giá, tin tức) | 5–15 phút | mô hình | ổn định |
| 5. Dựng payload báo cáo + export | 10–80 phút | schema + cổng bằng chứng | **đây là nút thắt còn lại** |
| 6. Giao file + câu trả lời cuối | < 1s | cổng trích dẫn | đã sửa: file đã giao thì không fail vì câu văn không lặp trích dẫn |
| 7. Hiển thị trên UI | realtime SSE | — | đã sửa 8 lỗi hiển thị |

Khâu 5 là nơi mọi lỗi còn lại tụ lại, và mỗi lỗi đều đã được đo:

- **Parser không hiểu markup của model** → URL nguồn bị nhiễm `</｜DSML｜` → cổng
  bằng chứng không khớp nguồn nào. Đã sửa (chấp nhận cả hai dạng thanh, gỡ
  markup khỏi tham số).
- **Cha trích dẫn trang mới đọc 1/5** → cổng chặn, nhưng lỗi không nói đọc
  tiếp từ đâu → 22 lần export sửa báo cáo thay vì đọc nốt. Đã sửa: lỗi kèm
  đúng lệnh đọc tiếp (tool + url + offset + số ký tự còn lại), và prompt cha
  dặn theo `next_offset` tới null.
- **Vòng sửa xoay mã lỗi** → thoát ngân sách sửa (đếm theo tool+mã lỗi).
  Đã sửa: ngân sách theo công cụ + tính cả `SOURCE_READ_INCOMPLETE`.
- **Payload lỗi gửi lại cả báo cáo** → context cha đầy bản sao của chính nó
  (105 lần microcompact trong 1 run). Đã sửa.
- **Số trong ô hiển thị bị từ chối** → mỗi lần sửa tốn 1 lượt LLM. Đã sửa:
  schema nhận số, lỗi kèm số thực có trong từng nguồn, hàng bảng tự điền
  attribution cấp hàng.
- **File đã giao vẫn bị báo "thất bại"** vì câu văn cuối không lặp trích dẫn.
  Đã sửa.

Điểm còn lại không phải lỗi hệ thống: số lần sửa export vẫn do mô hình quyết
định, nhưng giờ mỗi vòng sửa có đủ thông tin để sửa *đúng* chỗ, và vòng lặp
bị chặn ở 6 lần thay vì 22.

---

## 4. Giao diện: 5 lỗi khiến người dùng hiểu sai

### 4.1 "Đại lý 3/4" + 3 hàng "Bị Chặn" màu hổ phách (nghiêm trọng)

Backend khởi tạo mọi task có dependency ở trạng thái `blocked`
(`agent/src/swarm/presets.py:281`), còn giao diện đếm `blocked` là "đã xong"
(`SwarmStatusCard.tsx`) và hiển thị nó là **"Bị Chặn"** (icon ShieldAlert, nền
hổ phách).

Hệ quả: một review 4 vai lành mạnh hiển thị **"Đại lý 3/4"** (người dùng tưởng
xong 75%) và **3 hàng cảnh báo** (tưởng 3 vai đã lỗi), trong khi thực tế
**0/4 xong, 3 đang xếp hàng chờ**.

**Đã sửa**:
- `mapRosterTaskStatus`: task có `depends_on` và chưa chạy → trạng thái
  **"Chờ"** (xám, icon Circle). Chỉ task runtime báo blocked mới dùng
  "Bị Chặn".
- Bộ đếm "Đại lý xong N/M" chỉ tính vai **đã hoàn thành**.

### 4.2 Badge "Đang Chạy" kẹt vĩnh viễn (nghiêm trọng)

Giao diện chỉ tin sự kiện SSE. Mất `run_completed` (queue đầy 200 event, hoặc
reconnect vượt buffer 500) → card treo "Đang Chạy" dù run đã fail. Đường REST
`GET /swarm/runs/{id}` có sẵn nhưng nhánh gọi nó bị chặn bởi điều kiện luôn
sai (`!act().swarmRuns[fallback.runId]`).

**Đã sửa**: mỗi 20s, mọi run đang hoạt động được đối chiếu với server
(`mergeSwarmRunRoster` + `mergeSwarmRunUsage` + trạng thái run). Server là
nguồn sự thật: run đã xong thì card chuyển sang trạng thái kết thúc.

### 4.3 Cột "ĐẦU RA" hiển thị rác ("13 web.")

Backend gửi `worker_text` theo **delta** từng chunk; giao diện lấy dòng cuối
của chunk → hiển thị mảnh vỡ giữa câu. Cột này gần như vô dụng khi đang chạy.

**Đã sửa**: tích luỹ delta theo từng vai (giới hạn 4.000 ký tự) rồi hiển thị
dòng hoàn chỉnh cuối cùng.

### 4.4 Bộ đếm token của card trống suốt quá trình chạy

Sự kiện `worker_llm_usage` (mỗi lượt LLM của worker) **bị bỏ qua hoàn toàn**;
giao diện chỉ lấy token ở `task_completed`. Người dùng thấy token ở dòng
dưới (của agent cha) nhưng không thấy token của đội.

**Đã sửa**: xử lý `worker_llm_usage` → cộng dồn token theo vai và tính tổng
run, kèm nhãn nguồn token ("ước lượng"/"provider").

### 4.5 Vai đã chết bị "hồi sinh"

`task_started`/`tool_call` đặt thẳng trạng thái "running" vô điều kiện → một
sự kiện đến trễ làm vai đã fail hiện lại "Đang Chạy" (đúng triệu chứng "thấy
đang làm nhưng thực tế đã hỏng").

**Đã sửa**: không hồi sinh vai đã ở trạng thái kết thúc (done/failed/cancelled).

### 4.6 Các lỗi phụ đã sửa

| Lỗi | Sửa |
|---|---|
| `run_swarm` bị xếp vào giai đoạn "Lập kế hoạch nghiên cứu" → cả cuộc review 40 phút hiện như một bước lập kế hoạch | Thêm giai đoạn riêng "Nghiên cứu chuyên sâu" |
| `financial_rigor` bị xếp "Thu thập dữ liệu" (khớp chữ "financial") | Rule kiểm chứng được kiểm tra trước rule thu thập |
| `swarm.elapsed.minutesSeconds` thiếu đơn vị "s" (hiện "2m 42") | Bổ sung "s" cho vi + en |
| Thiếu bản dịch `deep_research_review`, `spawn_subagent` | Bổ sung cho **12 locale** (test parity) |
| `updateAgent` khớp bằng OR → task thứ hai của cùng một agent không bao giờ được cập nhật | Ưu tiên khớp chính xác theo `task_id` |
| Re-render ~60Hz: `visibleTimelineRows` không memo, 8 dòng vai không memo | `useMemo` + `memo` cho `StatusPill`, `WideAgentRow`, `NarrowAgentCard` |

### 4.7 Rà soát tính nhất quán của các giai đoạn hiển thị

Ảnh chụp màn hình của một lượt chạy thật lộ ra 5 chỗ hiển thị không nhất
quán — tất cả đều sửa và có test:

| Hiển thị sai | Thực tế | Nguyên nhân |
|---|---|---|
| Vai trò xếp `domain_analyst, critical_reviewer, research_editor, source_analyst` | Thứ tự pipeline là `sources → analysis → critique → editing` | Lúc chụp lớp, `run.tasks` bị thay bằng danh sách file của store (sắp theo tên) → nay giữ thứ tự khai báo |
| Cột THỜI GIAN hiện **"26m 60s"** | Vai chạy 27 phút | `Math.round(seconds % 60)` ra 60 → chuẩn hoá về 27m 00s |
| Cột DỤNG CỤ hiện **"Llm:default"** | Vai đang suy luận bằng model của phiên | Worker báo `llm:<model>`; giao diện hiện tên model (12 locale) |
| Cột ĐẦU RA hiện **"**Bản dữ liệu đủ kém bằng kiếm chín..."** | Văn bản của model bị cắt giữa từ, ký hiệu markdown lộ ra | Gỡ ký hiệu markdown + cắt tại ranh giới từ |
| Danh sách giai đoạn ghi "Triệu tập đội `deep_research_review`" rồi "Triệu tập đội `swarm-2026...`" | Cùng một đội | Lượt resume không mang `preset_name` → nay mang theo |

### 4.8 Bế tắc export: `SOURCE_READ_INCOMPLETE` không bao giờ có lối ra

Lượt chạy TCB trong app **thất bại**, không ra file. Chuỗi đo được từ trace
và `tool-results/*.json`:

| Bước | Bằng chứng |
|---|---|
| Export bị từ chối 4 lần | `export_research_report` → `SOURCE_READ_INCOMPLETE` (iter 36, 42, 48, 65) |
| Cổng không đưa ra lệnh đọc tiếp | `documents[].next_step = null` cho **cả 4 tài liệu**, trong khi `coverage.text_delivery_complete = false` |
| Model chỉ còn đoán offset | `read_url` với offset 5794 / 9285 / 12334 / 12338 / 12344 / 17000 / 10600… rồi `source_unreachable` (offset vượt độ dài) |
| Ngân sách sửa cạn → tool bị khoá | 4 lỗi cùng nhóm ≥ `FAILURE_FAMILY_BLOCK_THRESHOLD` |
| Run kết thúc sai lý do | `research_workflow_incomplete: SOURCE_CITATIONS_REQUIRED` — trong khi thực tế là **chưa có file nào được xuất** |

**Nguyên nhân gốc**: cổng tính `next_step` từ `coverage.returned_range.end`
— tức **cuối lần đọc cuối cùng**. Nhưng điều kiện "đọc đủ" là
`merged == [(0, total)]`: phải phủ hết đoạn, không được có lỗ hổng. Khi
người đọc bỏ sót một đoạn (rất dễ xảy ra: context của cha bị nén và mất
dấu vết vị trí đã đọc), `returned_range.end == total_chars` → `remaining = 0`
→ **không còn lệnh đọc nào**, trong khi tài liệu vẫn thiếu.

**Sửa**: coverage nay công bố `covered_ranges`, `first_uncovered_offset`
(ký tự đầu tiên còn nợ) và `chars_remaining`; cổng export dùng đúng offset
đó; trang chưa từng đọc thì được lệnh đọc từ đầu; trang đã đọc hết mà
phần trích xuất thiếu thì đánh dấu `reading_will_not_help` để bỏ nguồn.

Dựng lại bằng **đúng số liệu của lượt chạy thật**:

| Tài liệu | `total_chars` | Cổng cũ | Cổng mới |
|---|---|---|---|
| cafef.vn/…-techcombank | 14.254 | `next_step: null` | `read_url offset=6000`, còn 3.285 ký tự |
| tapchikinhtetaichinh.vn/… | 17.764 | `next_step: null` | `read_url offset=6000`, còn 6.344 ký tự |
| thuonghieucongluan.vn/loi-nhuan | 10.932 | `next_step: null` | `read_url offset=6000`, còn 284 ký tự |
| thuonghieucongluan.vn/tang-von | 7.797 | `next_step: null` | `read_url offset=6000`, còn 424 ký tự |

Ba lỗi đi kèm trong cùng lượt chạy:

| Lỗi | Sửa |
|---|---|
| Hết ngân sách sửa → bảo "kiểm tra schema" | Bảo đọc nốt khoảng còn nợ **hoặc bỏ nguồn đó** rồi xuất phần đã chứng minh |
| `identity_required` không nói làm gì | Nói rõ: gọi resolver một mình trước, rồi gọi tool dữ liệu ở lượt sau |
| `statement_source_not_configured` không nêu mã | Nêu mã và nói mọi statement/period của mã đó đều fail như nhau |
| Giai đoạn "Báo cáo" đỏ cả run dù đã xuất xong | Trạng thái giai đoạn theo **lượt gọi cuối**; số lỗi vẫn hiện bên cạnh |
| `export_research_report` bị xếp vào "Thu thập dữ liệu" | "re**search**" chứa "search" → nay có bảng tra tên chính xác |

### 4.9 Kiểm chứng bằng công cụ thật

Dựng lại bằng `read_document` thật trên một tệp 32.400 ký tự, đọc lỗm
(đầu + đuôi, bỏ giữa) rồi làm theo đúng lệnh `next_step`:

| Lượt | offset | max_chars | Kết quả |
|---|---|---|---|
| 1 | 6.580 | 22.820 | còn 16.276 ký tự |
| 2 | 13.124 | 16.276 | còn 9.733 ký tự |
| 3 | 19.667 | 9.733 | còn 3.190 ký tự |
| 4 | 26.210 | 3.190 | **`complete = true`** |

Lượt chạy thật dùng ~20 lượt `read_url` với offset đoán mò (5794, 9285,
12334, 12338, 12344, 17000, 10600…) và không bao giờ hoàn thành.

---

## 5. Kết quả kiểm chứng

| Bộ kiểm thử | Kết quả |
|---|---|
| Backend — **A/B song song** (worktree `d94c7a05` vs `a12ec1e0`) | baseline: **117 failed / 21.859 passed / 4 errors**<br>sau sửa: **117 failed / 21.865 passed / 4 errors**<br>→ **0 lỗi mới, 0 lỗi biến mất** (so từng dòng `FAILED`/`ERROR`); 117 lỗi là tập lỗi có sẵn (font PDF Arabic, perf signal alignment, đếm preset…) |
| Bộ test mới khoá bẫy export | `test_research_source_release.py` 23 passed (đọc lỗm → lệnh đọc đúng offset → export thành công; `read_document` dùng đúng `file_path`; trang chưa từng đọc) |
| `test_required_research_workflow.py` | 38 passed (file chưa tạo được thì báo đúng lý do, không phải "thiếu trích dẫn") |
| Frontend `vitest` (toàn bộ) | **1.198 passed, 0 failed** |
| `npx tsc -b` | exit 0 |
| `ruff` (các file đã sửa) | sạch |
| **Replay A/B trên transcript thật** | tái hiện **104.887 token** (khớp từng số với run thật) → bản cũ chết, bản mới cứu vãn (88.706 token) |

---

## 6. Giới hạn còn lại (không được che giấu)

- **Chưa chạy lại end-to-end với provider thật sau các sửa này.** Số liệu đo
  được trên run thật là của bản code **trước** khi sửa; hiệu quả của bản sửa
  được chứng minh bằng cơ chế (hysteresis + marker) chứ chưa đo lại end-to-end.
- Sửa prompt làm thay đổi hành vi của **mọi** preset swarm, không riêng preset
  review. Cần một lần chạy thật để xác nhận không làm giảm chất lượng phân
  tích.
- Bộ đệm của provider có thể hết TTL giữa chừng; cơ chế hysteresis chỉ loại
  bỏ nguồn mất cache **do chính hệ thống gây ra**, không loại bỏ TTL.
- Nếu một tool call bắt đầu trước mốc 90% còn treo, runtime vẫn cắt bằng layer
  deadline 60s và trả `failed` — không treo vô hạn.
- Cổng bằng chứng không đổi: vai thiếu lượt đọc dữ liệu thật, thiếu citation,
  hoặc tài liệu chưa đọc hết vẫn bị chặn. Các sửa này **không** nới lỏng gate.
