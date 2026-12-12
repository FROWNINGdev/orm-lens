# Sai lệch lược đồ

`orm-lens drift --path .` kiểm tra xem các migration còn mô tả đúng các model hay không.

Django có thể kiểm tra điều này bằng `makemigrations --check`. Lệnh đó cần một mô-đun settings hoạt động, một danh sách ứng dụng có thể nạp và toàn bộ thư viện bên thứ ba đã cài đặt. Với một bản sao mới lấy về, một môi trường ảo bị lỗi hoặc một tác vụ CI chủ động không khởi động dự án, ta không thể kiểm tra đúng lúc việc sửa lỗi còn ít tốn công.

ORM Lens kiểm tra trực tiếp từ mã nguồn. Trong mỗi ứng dụng, công cụ tái hiện các migration theo những quan hệ phụ thuộc mà phân tích tĩnh đọc được. Nếu nhiều migration có thể được tái hiện ở cùng một bước, công cụ sắp xếp theo tiền tố số, sau đó theo tên tệp. Các thao tác `CreateModel`, `AddField`, `RemoveField`, `RenameField`, `DeleteModel` và `RenameModel` xác định trạng thái của model và các trường để đối chiếu với `models.py`.

Phân tích tĩnh bỏ qua danh sách phụ thuộc được gán qua biến, chẳng hạn `dependencies = DEPS`. Điều này có thể làm sai thứ tự tái hiện và khiến một trường đã có migration bị báo thiếu. Nếu kết quả sai lệch khác với dự kiến, hãy đối chiếu thứ tự tái hiện với thứ tự migration của Django.

Công cụ bỏ qua `AlterField` vì thao tác này chỉ đổi kiểu hoặc tùy chọn của cột. Nó không đổi việc một trường có tồn tại hay không và không thể gây ra kiểu sai lệch mà lệnh này tìm.

## Hai hướng sai lệch, một hướng làm kiểm tra thất bại

| Sai lệch | Ý nghĩa | Mã thoát |
|---|---|---|
| Có khai báo trong `models.py` nhưng không có migration tương ứng | Model đã được chỉnh mà chưa chạy `makemigrations`. Cột không tồn tại và truy vấn đầu tiên dùng cột đó sẽ lỗi. | **1** |
| Model được khai báo trong mã nhưng vắng mặt trong trạng thái tái hiện từ migration | Sai lệch ảnh hưởng đến cả bảng. | **1** |
| Có trong migration nhưng không còn được khai báo | Không có mã nào đọc cột này. Thường không ảnh hưởng, nhưng đôi khi là cột đang xóa dở và vẫn còn ràng buộc `NOT NULL`. | 0 |
| Migration tạo bảng nhưng không tìm thấy model | Có thể là bảng cũ hoặc model nằm ngoài cây mã nguồn đã phân tích. | 0 |

Quy tắc chỉ cho một hướng làm kiểm tra thất bại vì phân tích tĩnh không quan sát được các trường mà Django tính khi import. Ví dụ gồm lớp cơ sở trừu tượng được phân giải qua metaclass, trường do mixin bên thứ ba thêm vào và các model có thể thay thế. Công cụ báo chúng như phần dư trong migration. Nếu chỉ vì những trường hợp đó mà CI thất bại, người dùng sẽ có xu hướng luôn bật `--exit-zero` và mất lợi ích của phép kiểm tra.

Công cụ bỏ qua `id` ở cả hai hướng. Django tự thêm trường này nếu không được cấu hình khác, nên việc migration không liệt kê `id` không phải là sai lệch.

## Cách dùng

```bash
orm-lens drift --path .            # text, exit 1 on blocking drift
orm-lens drift --format json       # machine-readable
orm-lens drift --exit-zero         # report without failing the build
```

```
!! blocking — models declare something no migration creates; it will not exist at runtime
 ~ advisory — migrations keep something models no longer declare; harmless at runtime

!! blog.post:
     declared but never migrated: author
       the column will be missing at runtime

summary: 1 model(s) drifted, 1 blocking, 2 migration(s) replayed
```

Mỗi mục có một ký hiệu. Hai dòng chú giải phía trên mô tả ý nghĩa của chúng, và `orm-lens drift --help` cũng in hai dòng này. Khi không có sai lệch, công cụ bỏ phần chú giải vì không có mục nào cần đánh dấu.

Các mục làm kiểm tra thất bại luôn đứng đầu kết quả để vấn đề có thể gây lỗi khi chạy được nhìn thấy trước tiên. Với JSON, mỗi mục có sẵn thuộc tính `"blocking": true | false` để máy đọc trực tiếp.

## Trong CI

```yaml
- uses: FROWNINGdev/orm-lens@action-v1
  with:
    command: drift
```

Lệnh không cần cơ sở dữ liệu, mô-đun settings hay thư viện phụ thuộc đã cài đặt. Vì vậy nó chạy được ngay trên một bản sao mã nguồn mới lấy về, giống các lệnh khác của công cụ.

## Cấu trúc JSON

```jsonc
{
  "drifted": [
    {
      "app": "blog",
      "model": "post",
      "missingInMigrations": ["author"],
      "missingInModels": [],
      "onlyInModels": false,
      "onlyInMigrations": false,
      "blocking": true
    }
  ],
  "summary": { "apps": 1, "migrations": 2, "drifted": 1, "blocking": 1 }
}
```

## Những giới hạn cần biết

- **Ứng dụng không có thư mục `migrations` không được kiểm tra.** Không có gì để đối chiếu với các model của nó, nên chúng không làm đổi mã thoát, kể cả khi Django cần một migration đầu tiên. Ngoại lệ là khi không gian làm việc có một ứng dụng khác cùng nhãn và có migration: model của cả hai được so sánh chung.
- **So sánh theo từng model, trong từng ứng dụng.** Công cụ không phân giải đích `ForeignKey` sang ứng dụng khác. Mỗi model được kiểm tra dựa trên tập hợp trường của chính nó.
- **Migration không phân tích cú pháp được sẽ bị bỏ qua.** Một tệp lỗi không làm mất toàn bộ trạng thái của ứng dụng. Tuy nhiên, các thao tác trong tệp đó không được tái hiện, nên công cụ có thể báo một sai lệch không có thật.
- **Trường được thêm ngoài `models.py`** qua `add_to_class` hay mixin lúc chạy có thể bị báo là có trong migration nhưng không còn khai báo. Đây là một lý do hướng đó không làm kiểm tra thất bại.

## Liên quan

- [`migration-risk`](migrations.md) giúp đánh giá một migration cụ thể có rủi ro khi chạy hay không.
- [`blast-radius`](blast-radius.md) cho biết những gì bị ảnh hưởng khi đổi lược đồ.
