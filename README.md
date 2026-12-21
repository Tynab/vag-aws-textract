# vag-aws-textract (LegalSight)

Kho tài liệu pháp lý dạng scan với **Visual Augmented Generation (VAG)**: tải PDF/ảnh lên,
Amazon Textract nhận dạng chữ, Pinecone tìm đúng trang liên quan, rồi OpenAI trả lời câu hỏi
dựa trên cả văn bản OCR lẫn ảnh trang gốc, kèm trích dẫn bấm vào để xem lại trang đó.

> Kết quả chỉ hỗ trợ nghiên cứu, không thay thế tư vấn pháp lý.

## Kiến trúc

```
Trình duyệt ──► Next.js (vag-aws-textract-fe)
                  └─ /api/v1/* proxy (giữ phiên trong cookie httpOnly) ──► FastAPI (vag-aws-textract-be)
                                                                              ├─ PostgreSQL: người dùng, tài liệu, nhật ký, lịch sử hỏi
                                                                              ├─ S3: tệp gốc, kết quả Textract, ảnh từng trang
                                                                              ├─ Textract (bất đồng bộ): LAYOUT + TABLES
                                                                              ├─ OpenAI: embedding và trả lời có ảnh
                                                                              └─ Pinecone: vector, mỗi người dùng một namespace
Worker (python -m app.worker) ── poll Textract hoặc đọc SQS ──► lập chỉ mục
```

Luồng một tài liệu:

1. `POST /api/v1/documents` kiểm tra tệp theo **nội dung** (PDF, PNG, JPEG, TIFF), số trang
   (`MAX_DOCUMENT_PAGES`), giới hạn của Textract (PNG/JPEG ≤ 10 MB, ảnh ≤ 10.000 điểm ảnh mỗi
   cạnh, PDF không mật khẩu) và hạn mức trang mỗi 24 giờ, lưu lên S3 rồi khởi chạy Textract.
2. Worker biết job xong (hỏi Textract định kỳ ở chế độ `poll`, hoặc nhận thông báo SNS → SQS ở
   chế độ `sqs`), đọc kết quả theo thứ tự đọc của LAYOUT (giữ đúng văn bản nhiều cột, bảng ghi
   thành từng hàng `ô | ô`), lưu ảnh JPEG từng trang, tạo embedding và đẩy lên Pinecone.
3. Worker ghi "nhịp tim" sau mỗi bước. Nếu worker chết giữa chừng, sau
   `PROCESSING_STALE_MINUTES` phút tài liệu được worker khác nhận lại; job Textract không về sau
   `TEXTRACT_JOB_TIMEOUT_HOURS` giờ bị đánh dấu lỗi. Tài liệu lỗi có thể **Xử lý lại**.
4. Khi hỏi, hệ thống tìm các đoạn gần nhất (có thể giới hạn theo tài liệu đã chọn hoặc mã hồ sơ),
   gửi văn bản OCR cùng tối đa `MAX_ANSWER_IMAGES` ảnh trang cho mô hình và trả về câu trả lời có
   trích dẫn [Tên tài liệu, trang N].

## Chạy bằng Docker Compose

Cần tài khoản AWS (S3 + Textract cùng Region), OpenAI và Pinecone.

```bash
cp .env.example .env
# Điền APP_SECRET_KEY (openssl rand -hex 32), POSTGRES_PASSWORD, khoá AWS/OpenAI/Pinecone, S3_BUCKET
docker compose up --build
```

Mở http://localhost:3000. Compose chạy `alembic upgrade head` trước khi API và worker khởi động.

## Chạy từng phần khi phát triển

Backend (Python 3.12):

```bash
cd vag-aws-textract-be
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env   # rồi điền giá trị
alembic upgrade head
uvicorn app.main:app --reload       # API ở :8000, tài liệu API ở /docs (tắt khi APP_ENV=production)
python -m app.worker                # worker, ở một terminal khác
```

Frontend (Node 22):

```bash
cd vag-aws-textract-fe
cp .env.example .env.local
npm ci
npm run dev
```

## Kiểm thử

```bash
# Backend: lint, kiểu, test. Test API/worker cần một database PostgreSQL bỏ đi được.
cd vag-aws-textract-be
ruff check . && ruff format --check . && mypy app tests
TEXTRACT_TEST_DATABASE=textract_test PGHOST=localhost PGUSER=postgres pytest

# Frontend
cd vag-aws-textract-fe
npm run format:check && npm run lint && npm run typecheck && npm test && npm run build
```

`e2e/` chứa kiểm thử Playwright chạy trên trình duyệt thật với API thật, PostgreSQL thật, còn
AWS, OpenAI và Pinecone được giả lập bởi `python -m tests.e2e_server` (xem đầu tệp đó). CI chạy
toàn bộ các bước trên ở mỗi pull request.

## Cấu hình chính (backend)

| Biến | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `APP_SECRET_KEY` | (bắt buộc) | Khoá ký phiên, tối thiểu 32 ký tự |
| `APP_ENV` | `development` | `production` tắt `/docs` và từ chối khoá mẫu |
| `ALLOW_REGISTRATION` | `true` | Tắt để chỉ người đã có tài khoản dùng được |
| `MAX_UPLOAD_MB` / `MAX_DOCUMENT_PAGES` | `200` / `500` | Giới hạn mỗi tệp (đặt `MAX_UPLOAD_MB` giống nhau ở web) |
| `DAILY_PAGE_QUOTA` / `DAILY_QUERY_QUOTA` | `2000` / `300` | Hạn mức mỗi người mỗi 24 giờ, `0` là không giới hạn |
| `TEXTRACT_COMPLETION_MODE` | `poll` | `sqs` cho production (cần `TEXTRACT_SNS_TOPIC_ARN`, `TEXTRACT_SNS_ROLE_ARN`, `TEXTRACT_SQS_QUEUE_URL`) |
| `TEXTRACT_FEATURE_TYPES` | `LAYOUT,TABLES` | Thêm `FORMS` chỉ khi cần (đắt hơn và hiện không được dùng) |
| `POSTGRES_SSLMODE` | `disable` | `require`, `verify-ca`, `verify-full` khi dùng RDS |
| `PINECONE_INDEX_HOST` | (trống) | Đặt để bỏ qua bước tra cứu/tạo index |

Toàn bộ biến có trong `vag-aws-textract-be/.env.example`.

## Quyền AWS cần có

API và worker dùng chung một IAM role (hoặc khoá) với quyền tối thiểu:

- `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject`, `s3:ListBucket`, `s3:GetBucketLocation` trên
  bucket (giới hạn theo `S3_PREFIX` nếu được);
- `textract:StartDocumentAnalysis`, `textract:GetDocumentAnalysis`;
- chế độ `sqs`: `sqs:ReceiveMessage`, `sqs:DeleteMessage` trên hàng đợi, và `iam:PassRole` cho role
  mà Textract dùng để publish lên SNS;
- dùng `S3_KMS_KEY_ID`: `kms:GenerateDataKey`, `kms:Decrypt` trên khoá đó.
