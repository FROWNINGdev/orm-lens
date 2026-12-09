# Tài liệu tham khảo quy tắc

Mỗi mã `DOL` là một rule lint mà extension VS Code áp dụng ngay khi bạn gõ code. Các lệnh CLI (`nplusone`, `migration-risk`, `blast-radius`) chạy cùng phân tích đó ở quy mô toàn dự án.

Các quy tắc chưa được dịch có trong [tài liệu tham khảo đầy đủ bằng tiếng Anh](../../../rules/README.md).

## Quy tắc queryset

| Mã | Tiêu đề | Danh mục | Mức độ mặc định | Khả năng áp dụng |
|---|---|---|---|---|
| [DOL001](DOL001.md) | Ưu tiên `.exists()` thay vì `.count() > 0` | queryset | info | safe |
| [DOL002](DOL002.md) | Ưu tiên `not .exists()` thay vì `.count() == 0` | queryset | info | safe |
| [DOL003](DOL003.md) | Ưu tiên `not .exists()` thay vì `.first() is None` | queryset | info | safe |
| [DOL004](DOL004.md) | Ưu tiên `.exists()` thay vì `.first() is not None` | queryset | info | safe |
| [DOL005](DOL005.md) | Cân nhắc dùng `Q(...)` thay vì chuỗi `.filter().exclude()` | queryset | hint | suggestion |
| [DOL006](DOL006.md) | Bỏ `list()` bọc ngoài QuerySet trong vòng lặp for | queryset | info | suggestion |
| [DOL007](DOL007.md) | Có thể xảy ra N+1: truy cập thuộc tính bên trong vòng lặp for | queryset | warning | unsafe |

## Quy tắc tính đúng đắn

| Mã | Tiêu đề | Danh mục | Mức độ mặc định | Khả năng áp dụng |
|---|---|---|---|---|
| [DOL008](DOL008.md) | Tên trường trong biểu thức tra cứu có vẻ bị viết sai | correctness | warning | suggestion |

## Quy tắc định nghĩa model

| Mã | Tiêu đề | Danh mục | Mức độ mặc định | Khả năng áp dụng |
|---|---|---|---|---|
| [DOL011](DOL011.md) | `null=True` trên CharField/TextField | model | warning | suggestion |
| [DOL012](DOL012.md) | Model không có phương thức `__str__` | model | info | suggestion |
| [DOL013](DOL013.md) | ForeignKey hoặc OneToOneField thiếu `on_delete` | model | error | suggestion |
| [DOL014](DOL014.md) | CharField thiếu `max_length` | model | error | suggestion |
| [DOL015](DOL015.md) | TextField có `max_length` không tác động đến DB | model | hint | suggestion |

## Quy tắc datetime

| Mã | Tiêu đề | Danh mục | Mức độ mặc định | Khả năng áp dụng |
|---|---|---|---|---|
| [DOL021](DOL021.md) | `datetime.now()` nên được thay bằng `timezone.now()` | datetime | warning | suggestion |
| [DOL022](DOL022.md) | `datetime.utcnow()` đã bị đánh dấu không nên dùng | datetime | warning | suggestion |

## Quy tắc form và template

| Mã | Tiêu đề | Danh mục | Mức độ mặc định | Khả năng áp dụng |
|---|---|---|---|---|
| [DOL031](DOL031.md) | Dùng `locals()` làm context cho `render()` | forms | warning | suggestion |
| [DOL032](DOL032.md) | `fields = '__all__'` trong `Meta` | forms | warning | unsafe |

## Công cụ phân tích CLI

| Lệnh | Chức năng |
|------|-----------|
| [nplusone](nplusone.md) | Phát hiện các pattern N+1 trên toàn dự án |
| [migration-risk](migrations.md) | Đánh giá file migration theo 16 quy tắc an toàn |
| [blast-radius](blast-radius.md) | Kết hợp migration risk với phân tích tham chiếu toàn codebase |
| [drift](drift.md) | Kiểm tra xem migration còn mô tả đúng các model hay không, như `makemigrations --check` nhưng không cần khởi động Django |
