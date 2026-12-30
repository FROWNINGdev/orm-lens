"""JPA entities read from Java source, checked against what Hibernate 6.6 builds."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from orm_lens.cli import main
from orm_lens.er_formats import build_dbml
from orm_lens.jpa_parser import _catalog, has_jpa_project, scan_jpa_models, snake_case
from orm_lens.models import ParsedModel
from orm_lens.parser import scan_workspace

SPRING_POM = """<project>
  <artifactId>shop</artifactId>
  <dependencies>
    <dependency>
      <groupId>org.springframework.boot</groupId>
      <artifactId>spring-boot-starter-data-jpa</artifactId>
    </dependency>
  </dependencies>
</project>
"""

HIBERNATE_POM = """<project>
  <artifactId>shop</artifactId>
  <dependencies>
    <dependency>
      <groupId>org.hibernate.orm</groupId>
      <artifactId>hibernate-core</artifactId>
    </dependency>
  </dependencies>
</project>
"""

SRC = "src/main/java/com/shop/"

SHOP = {
    "pom.xml": SPRING_POM,
    SRC + "BaseEntity.java": """package com.shop;

import jakarta.persistence.*;

@MappedSuperclass
public abstract class BaseEntity {
    @Id
    @GeneratedValue(strategy = GenerationType.IDENTITY)
    private Long id;

    @Version
    private Integer version;
}
""",
    SRC + "Address.java": """package com.shop;

import jakarta.persistence.Embeddable;

@Embeddable
public class Address {
    private String streetName;
    private String city;
}
""",
    SRC + "Status.java": """package com.shop;

public enum Status { ACTIVE, CLOSED }
""",
    SRC + "Customer.java": """package com.shop;

import jakarta.persistence.*;
import jakarta.validation.constraints.NotNull;
import java.util.*;

@Entity
@Table(name = "customers", uniqueConstraints = @UniqueConstraint(columnNames = {"email"}))
public class Customer extends BaseEntity {
    @Column(nullable = false, length = 100)
    private String firstName;

    @Column(unique = true)
    private String email;

    @NotNull
    private String lastName;

    private int loyaltyPoints;

    @Enumerated(EnumType.STRING)
    private Status status;

    @Lob
    private String notes;

    @Column(columnDefinition = "jsonb")
    private String settings;

    @Transient
    private String cached;

    private transient String scratch;

    private static int COUNT = 0;

    @Embedded
    private Address address;

    @Embedded
    @AttributeOverrides({
        @AttributeOverride(name = "streetName", column = @Column(name = "billing_street")),
        @AttributeOverride(name = "city", column = @Column(name = "billing_town"))
    })
    private Address billing;

    @OneToMany(mappedBy = "customer", cascade = CascadeType.ALL, orphanRemoval = true)
    private List<PurchaseOrder> orders = new ArrayList<>();

    @ManyToMany
    private Set<Tag> tags = new HashSet<>();

    @ElementCollection
    private Set<String> phoneNumbers = new HashSet<>();
}
""",
    SRC + "Tag.java": """package com.shop;

import jakarta.persistence.*;
import java.util.Set;

@Entity
public class Tag {
    @Id
    @Column(length = 20)
    private String code;

    @ManyToMany(mappedBy = "tags")
    private Set<Customer> customers;
}
""",
    SRC + "PurchaseOrder.java": """package com.shop;

import jakarta.persistence.*;
import java.math.BigDecimal;
import org.hibernate.annotations.OnDelete;
import org.hibernate.annotations.OnDeleteAction;

@Entity
public class PurchaseOrder extends BaseEntity {
    @ManyToOne(optional = false, fetch = FetchType.LAZY)
    @OnDelete(action = OnDeleteAction.CASCADE)
    private Customer customer;

    @OneToOne
    @JoinColumn(name = "invoice_ref")
    private Invoice invoice;

    @ManyToOne
    private Customer referrer;

    @Column(precision = 12, scale = 2)
    private BigDecimal totalAmount;
}
""",
    SRC + "Invoice.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class Invoice {
    @Id
    private Long id;

    @OneToOne(mappedBy = "invoice")
    private PurchaseOrder order;
}
""",
}


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _models(root: Path) -> dict[str, ParsedModel]:
    return {m.name: m for _, m in scan_jpa_models(root)[0]}


def _fields(model: ParsedModel) -> dict[str, Any]:
    return {f.name: f for f in model.fields}


def _row(model: ParsedModel, name: str) -> tuple[Any, ...]:
    f = _fields(model)[name]
    return (f.type, f.args, f.nullable, f.primary_key)


def _fk(model: ParsedModel, name: str) -> tuple[Any, ...]:
    f = _fields(model)[name]
    assert f.is_relation, name
    return (f.related_model, f.relation_kind, f.on_delete, tuple(f.key_columns), tuple(f.references))


@pytest.mark.parametrize(
    ("name", "camel", "snake"),
    [("OrderItem", "order_item", "order_item"), ("firstName", "first_name", "first_name"),
     ("HTTPServer", "httpserver", "httpserver"), ("address1Line", "address1line", "address1_line"),
     ("billing.city", "billing_city", "billing_city"), ("id", "id", "id"), ("PDFFile", "pdffile", "pdffile")],
)
def test_snake_case_as_hibernate(name: str, camel: str, snake: str) -> None:
    assert snake_case(name) == camel
    assert snake_case(name, digits=True) == snake


def test_has_jpa_project(tmp_path: Path) -> None:
    assert not has_jpa_project(tmp_path)
    _write(tmp_path, {"a/pom.xml": "<project><artifactId>a</artifactId></project>"})
    assert not has_jpa_project(tmp_path)
    _write(tmp_path, {"b/c/build.gradle.kts": 'dependencies { implementation("jakarta.persistence:jakarta.persistence-api:3.1.0") }'})
    assert has_jpa_project(tmp_path)
    assert not has_jpa_project(tmp_path, max_depth=1)


def test_spring_boot_tables_and_columns(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, SHOP))
    customer = models["Customer"]
    assert customer.orm == "jpa"
    assert customer.app_name == "jpa"
    assert customer.table_name == "customers"
    assert customer.meta["namingStrategy"] == "CamelCaseToUnderscoresNamingStrategy"
    assert list(_fields(customer)) == [
        "id", "version", "first_name", "email", "last_name", "loyalty_points", "status", "notes", "settings",
        "street_name", "city", "billing_street", "billing_town",
    ]
    assert _row(customer, "id") == ("Long", "NOT NULL GENERATED IDENTITY", False, True)
    assert _row(customer, "version")[1] == "VERSION"
    assert _row(customer, "first_name") == ("String(100)", "NOT NULL", False, False)
    assert _row(customer, "email") == ("String", "UNIQUE", True, False)
    # The table's unique constraint covers email alone.
    assert [f.name for f in customer.fields if "UNIQUE" in f.args.split()] == ["email"]
    # Bean Validation's @NotNull makes Hibernate write NOT NULL.
    assert _row(customer, "last_name")[1:3] == ("NOT NULL", False)
    # A primitive can't hold null.
    assert _row(customer, "loyalty_points") == ("int", "NOT NULL", False, False)
    assert _row(customer, "status")[1] == "ENUM(STRING)"
    assert _row(customer, "notes")[1] == "LOB"
    assert _row(customer, "settings")[0] == "jsonb"
    assert customer.fields[0].inherited_from == "BaseEntity"
    # The entity name, in snake_case, when @Table doesn't name the table.
    assert models["PurchaseOrder"].table_name == "purchase_order"
    assert _row(models["PurchaseOrder"], "total_amount")[0] == "BigDecimal(12, 2)"
    assert _row(models["Tag"], "code") == ("String(20)", "NOT NULL", False, True)


def test_spring_boot_keys(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, SHOP))
    order = models["PurchaseOrder"]
    # optional = false: NOT NULL; @OnDelete: the database deletes the orders.
    assert _row(order, "customer_id")[1:3] == ("NOT NULL", False)
    assert _fk(order, "customer_id") == ("Customer", "ForeignKey", "CASCADE", ("customer_id",), ("id",))
    assert _fk(order, "referrer_id") == ("Customer", "ForeignKey", "NO_ACTION", ("referrer_id",), ("id",))
    assert _row(order, "referrer_id")[2] is True
    # A one-to-one key is unique.
    assert _fk(order, "invoice_ref")[1] == "OneToOneField"
    assert "UNIQUE" in _row(order, "invoice_ref")[1]
    # mappedBy: the key is on the other side.
    assert set(_fields(models["Invoice"])) == {"id"}
    # cascade is the EntityManager's, not the database's: in meta, not on_delete.
    assert models["Customer"].meta["ormCascade"] == "orders: ALL, orphanRemoval"
    # Spring Boot's join table: the owner's table and the property.
    tags = models["customers_tags"]
    assert tags.meta["joinTable"] == "Customer.tags"
    assert _fk(tags, "customers_id") == ("Customer", "ForeignKey", "NO_ACTION", ("customers_id",), ("id",))
    assert _fk(tags, "tags_code") == ("Tag", "ForeignKey", "NO_ACTION", ("tags_code",), ("code",))
    assert tags.meta["primaryKey"] == "customers_id, tags_code"
    phones = models["customer_phone_numbers"]
    assert phones.meta["collectionTable"] == "Customer.phoneNumbers"
    assert _fk(phones, "customer_id")[0] == "Customer"
    assert _row(phones, "phone_numbers")[:3] == ("String", "", True)
    # A set's element is in the key only when it can't be null.
    assert "primaryKey" not in phones.meta


PLAIN = {
    "pom.xml": HIBERNATE_POM,
    SRC + "Author.java": """package com.shop;

import javax.persistence.*;
import java.util.*;

@Entity(name = "Writer")
public class Author {
    @Id
    private Long authorId;

    private String fullName;

    @ManyToMany
    private Set<Book> books;

    @OneToMany
    private List<Award> awards;

    @ElementCollection
    @OrderColumn
    private List<String> nicknames;
}
""",
    SRC + "Book.java": """package com.shop;

import javax.persistence.*;
import java.util.Set;

@Entity
public class Book {
    @Id
    private Long id;

    @ManyToMany(mappedBy = "books")
    private Set<Author> authors;

    @ManyToOne
    @JoinColumn(nullable = false)
    private Author mainAuthor;
}
""",
    SRC + "Award.java": """package com.shop;

import javax.persistence.*;

@Entity
public class Award {
    @Id
    private Long id;
}
""",
}


def test_jpa_names_without_spring(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, PLAIN))
    writer = models["Author"]
    # The entity name is the table name; columns are named as written.
    assert writer.table_name == "Writer"
    assert writer.meta["namingStrategy"] == "PhysicalNamingStrategyStandardImpl"
    assert list(_fields(writer)) == ["authorId", "fullName"]
    # <property>_<referenced column>.
    assert _fk(models["Book"], "mainAuthor_authorId")[:2] == ("Author", "ForeignKey")
    assert _row(models["Book"], "mainAuthor_authorId")[1:3] == ("NOT NULL", False)
    # JPA's join table: both entity names; the owner's key is named after
    # the property on the other side.
    books = models["Writer_Book"]
    assert list(_fields(books)) == ["authors_authorId", "books_id"]
    assert books.meta["primaryKey"] == "authors_authorId, books_id"
    # A one-to-many join table: the owner's entity name, and each award once.
    awards = models["Writer_Award"]
    assert list(_fields(awards)) == ["Writer_authorId", "awards_id"]
    assert "UNIQUE" in _row(awards, "awards_id")[1]
    assert _fk(awards, "awards_id")[1] == "OneToOneField"
    # A list's order column joins the key.
    nicknames = models["Writer_nicknames"]
    assert list(_fields(nicknames)) == ["Writer_authorId", "nicknames_ORDER", "nicknames"]
    assert nicknames.meta["primaryKey"] == "Writer_authorId, nicknames_ORDER"


def test_annotations_count_only_from_jpa(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Fake.java": """package com.shop;

import com.example.Entity;

@Entity
public class Fake {
    private Long id;
}
""",
        SRC + "Real.java": """package com.shop;

@jakarta.persistence.Entity
public class Real {
    @jakarta.persistence.Id
    private Long id;
}
""",
        "src/test/java/com/shop/TestOnly.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class TestOnly { @Id private Long id; }
""",
        "target/generated/com/shop/Built.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class Built { @Id private Long id; }
""",
        "other/build.gradle": "dependencies { implementation 'org.slf4j:slf4j-api' }\n",
        "other/src/main/java/Ignored.java": """import jakarta.persistence.*;

@Entity
public class Ignored { @Id private Long id; }
""",
    })
    assert set(_models(tmp_path)) == {"Real"}


def test_naming_strategy_from_configuration(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": SPRING_POM,
        "src/main/resources/application.yml": """spring:
  jpa:
    hibernate:
      naming:
        physical-strategy: org.hibernate.boot.model.naming.PhysicalNamingStrategyStandardImpl
""",
        SRC + "LineItem.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class LineItem {
    @Id
    private Long itemId;
}
""",
    })
    item = _models(tmp_path)["LineItem"]
    assert item.table_name == "LineItem"
    assert list(_fields(item)) == ["itemId"]


def test_snake_case_strategy_keeps_quoted_names(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": SPRING_POM,
        "src/main/resources/application.properties": (
            "spring.jpa.hibernate.naming.physical-strategy="
            "org.hibernate.boot.model.naming.PhysicalNamingStrategySnakeCaseImpl\n"
        ),
        SRC + "Place.java": """package com.shop;

import jakarta.persistence.*;

@Entity
@Table(name = "`PlaceList`")
public class Place {
    @Id
    private Long id;

    private String address1Line;
}
""",
    })
    place = _models(tmp_path)["Place"]
    assert place.meta["namingStrategy"] == "PhysicalNamingStrategySnakeCaseImpl"
    assert place.table_name == "PlaceList"
    assert "address1_line" in _fields(place)


def test_spring_boot_4_uses_snake_case_impl(tmp_path: Path) -> None:
    pom = SPRING_POM.replace(
        "<artifactId>shop</artifactId>",
        "<parent><artifactId>spring-boot-starter-parent</artifactId><version>4.0.1</version></parent>\n"
        "  <artifactId>shop</artifactId>",
    )
    _write(tmp_path, {
        "pom.xml": pom,
        SRC + "Place.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class Place {
    @Id
    private Long id;

    private String address1Line;
}
""",
    })
    place = _models(tmp_path)["Place"]
    assert place.meta["namingStrategy"] == "PhysicalNamingStrategySnakeCaseImpl"
    assert "address1_line" in _fields(place)


def test_custom_strategy_is_labelled(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": SPRING_POM,
        "src/main/resources/application.properties": (
            "spring.jpa.hibernate.naming.physical-strategy=com.shop.PrefixNamingStrategy\n"
        ),
        SRC + "Place.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class Place { @Id private Long placeId; }
""",
    })
    place = _models(tmp_path)["Place"]
    assert place.meta["namingStrategy"].startswith("com.shop.PrefixNamingStrategy (not read;")
    assert "place_id" in _fields(place)


def test_eclipselink_names_as_written(tmp_path: Path) -> None:
    _write(tmp_path, {
        "build.gradle": (
            "dependencies {\n  implementation 'org.springframework.boot:spring-boot-starter-data-jpa'\n"
            "  implementation 'org.eclipse.persistence:org.eclipse.persistence.jpa'\n}\n"
        ),
        SRC + "Place.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class Place { @Id private Long placeId; }
""",
    })
    place = _models(tmp_path)["Place"]
    assert "placeId" in _fields(place)
    assert "EclipseLink" in place.meta["namingStrategy"]


INHERITANCE = {
    "pom.xml": SPRING_POM,
    SRC + "Payment.java": """package com.shop;

import jakarta.persistence.*;

@Entity
@Inheritance(strategy = InheritanceType.SINGLE_TABLE)
@DiscriminatorColumn(name = "kind")
public class Payment {
    @Id
    private Long id;

    private long amount;
}
""",
    SRC + "CardPayment.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class CardPayment extends Payment {
    private int lastDigits;

    @Column(nullable = false)
    private String brand;
}
""",
    SRC + "Vehicle.java": """package com.shop;

import jakarta.persistence.*;

@Entity
@Inheritance(strategy = InheritanceType.JOINED)
public class Vehicle {
    @Id
    private Long id;

    private String plate;
}
""",
    SRC + "Truck.java": """package com.shop;

import jakarta.persistence.*;

@Entity
@PrimaryKeyJoinColumn(name = "vehicle_id")
public class Truck extends Vehicle {
    private int axles;
}
""",
    SRC + "Animal.java": """package com.shop;

import jakarta.persistence.*;

@Entity
@Inheritance(strategy = InheritanceType.TABLE_PER_CLASS)
public abstract class Animal {
    @Id
    private Long id;

    private String name;
}
""",
    SRC + "Dog.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class Dog extends Animal {
    private boolean goodBoy;
}
""",
}


def test_single_table_inheritance(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, INHERITANCE))
    payment = models["Payment"]
    assert "CardPayment" not in models
    assert list(_fields(payment)) == ["id", "amount", "kind", "last_digits", "brand"]
    assert _row(payment, "kind")[:3] == ("String(31)", "NOT NULL", False)
    # A subclass's columns can't be NOT NULL in a shared table, unless the
    # mapping says so.
    assert _row(payment, "last_digits")[1:3] == ("", True)
    assert _row(payment, "brand")[1:3] == ("NOT NULL", False)
    assert _row(payment, "amount")[1:3] == ("NOT NULL", False)


def test_joined_and_table_per_class_inheritance(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, INHERITANCE))
    truck = models["Truck"]
    assert list(_fields(truck)) == ["vehicle_id", "axles"]
    assert _row(truck, "vehicle_id")[3] is True
    assert _fk(truck, "vehicle_id")[:2] == ("Vehicle", "OneToOneField")
    assert list(_fields(models["Dog"])) == ["id", "name", "good_boy"]
    # An abstract TABLE_PER_CLASS root has no table.
    assert "Animal" not in models


def test_embedded_id_id_class_and_maps_id(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": SPRING_POM,
        SRC + "OrderLineId.java": """package com.shop;

import jakarta.persistence.*;
import java.io.Serializable;

@Embeddable
public class OrderLineId implements Serializable {
    private Long orderId;
    private Integer lineNo;
}
""",
        SRC + "OrderLine.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class OrderLine {
    @EmbeddedId
    private OrderLineId id;

    private int quantity;
}
""",
        SRC + "Seat.java": """package com.shop;

import jakarta.persistence.*;

@Entity
@IdClass(SeatKey.class)
public class Seat {
    @Id
    private String row;

    @Id
    private int number;
}
""",
        SRC + "SeatKey.java": """package com.shop;

public class SeatKey { private String row; private int number; }
""",
        SRC + "User.java": """package com.shop;

import jakarta.persistence.*;

@Entity
@Table(name = "users")
public class User { @Id private Long id; }
""",
        SRC + "Profile.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class Profile {
    @Id
    private Long id;

    @OneToOne
    @MapsId
    private User user;
}
""",
    })
    models = _models(tmp_path)
    line = models["OrderLine"]
    assert [f.name for f in line.fields if f.primary_key] == ["order_id", "line_no"]
    assert line.meta["primaryKey"] == "order_id, line_no"
    assert [f.name for f in models["Seat"].fields if f.primary_key] == ["row", "number"]
    profile = models["Profile"]
    assert list(_fields(profile)) == ["user_id"]
    assert _row(profile, "user_id")[3] is True
    assert _fk(profile, "user_id")[:2] == ("User", "OneToOneField")


def test_one_to_many_join_column_and_composite_keys(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": SPRING_POM,
        SRC + "Cart.java": """package com.shop;

import jakarta.persistence.*;
import java.util.List;

@Entity
public class Cart {
    @Id
    private Long id;

    @OneToMany
    @JoinColumn(name = "cart_ref")
    private List<CartItem> items;
}
""",
        SRC + "CartItem.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class CartItem {
    @Id
    private Long id;

    @ManyToOne
    @JoinColumns({
        @JoinColumn(name = "wh_region", referencedColumnName = "region"),
        @JoinColumn(name = "wh_code", referencedColumnName = "code")
    })
    private Warehouse warehouse;
}
""",
        SRC + "Warehouse.java": """package com.shop;

import jakarta.persistence.*;

@Entity
@IdClass(WarehouseKey.class)
public class Warehouse {
    @Id private String region;
    @Id private String code;
}
""",
        SRC + "WarehouseKey.java": "package com.shop;\n\npublic class WarehouseKey { String region; String code; }\n",
    })
    models = _models(tmp_path)
    item = models["CartItem"]
    # A one-to-many @JoinColumn puts the key in the target's table.
    assert _fk(item, "cart_ref")[:2] == ("Cart", "ForeignKey")
    assert _fk(item, "wh_region") == (
        "Warehouse", "ForeignKey", "NO_ACTION", ("wh_region", "wh_code"), ("region", "code"),
    )
    assert "Cart_items" not in models and "cart_items" not in models


def test_on_delete_from_the_inverse_side(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": SPRING_POM,
        SRC + "Post.java": """package com.shop;

import jakarta.persistence.*;
import java.util.List;
import org.hibernate.annotations.OnDelete;
import org.hibernate.annotations.OnDeleteAction;

@Entity
public class Post {
    @Id
    private Long id;

    @OneToMany(mappedBy = "post")
    @OnDelete(action = OnDeleteAction.CASCADE)
    private List<Comment> comments;
}
""",
        SRC + "Comment.java": """package com.shop;

import jakarta.persistence.*;
import org.hibernate.annotations.OnDelete;
import org.hibernate.annotations.OnDeleteAction;

@Entity
public class Comment {
    @Id
    private Long id;

    @ManyToOne
    private Post post;

    @ManyToOne
    @OnDelete(action = OnDeleteAction.SET_NULL)
    private Comment parent;
}
""",
    })
    comment = _models(tmp_path)["Comment"]
    assert _fk(comment, "post_id")[2] == "CASCADE"
    assert _fk(comment, "parent_id")[2] == "SET_NULL"


def test_constants_and_static_imports(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": SPRING_POM,
        SRC + "Names.java": """package com.shop;

public final class Names {
    public static final String PREFIX = "app_";
    public static final String TABLE = PREFIX + "accounts";
    public static final String EMAIL = "email_address";
}
""",
        SRC + "Account.java": """package com.shop;

import jakarta.persistence.*;
import static com.shop.Names.EMAIL;

@Entity
@Table(name = Names.TABLE, schema = "billing")
public class Account {
    @Id
    private Long id;

    @Column(name = EMAIL, length = 320)
    private String email;
}
""",
    })
    account = _models(tmp_path)["Account"]
    assert account.table_name == "billing.app_accounts"
    assert account.meta["schema"] == "billing"
    assert _row(account, "email_address")[0] == "String(320)"


def test_property_access_and_multi_module(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": "<project><artifactId>parent</artifactId><modules><module>core</module></modules></project>",
        "core/pom.xml": SPRING_POM.replace("shop", "core"),
        "core/src/main/java/com/shop/Meter.java": """package com.shop;

import jakarta.persistence.*;

@Entity
public class Meter {
    private Long id;
    private String serialNo;

    @Id
    public Long getId() { return id; }

    @Column(name = "serial")
    public String getSerialNo() { return serialNo; }

    @Transient
    public String getLabel() { return "x"; }
}
""",
    })
    meter = _models(tmp_path)["Meter"]
    assert list(_fields(meter)) == ["id", "serial"]


def test_unique_index_and_unknown_target(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": SPRING_POM,
        SRC + "Device.java": """package com.shop;

import jakarta.persistence.*;
import com.vendor.Firmware;

@Entity
@Table(indexes = {@Index(columnList = "serialCode", unique = true), @Index(columnList = "model, maker")})
public class Device {
    @Id
    private Long id;

    private String serialCode;
    private String model;
    private String maker;

    @ManyToOne
    @JoinColumn(name = "firmware_id", nullable = false)
    private Firmware firmware;
}
""",
    })
    device = _models(tmp_path)["Device"]
    assert [f.name for f in device.fields if "UNIQUE" in f.args.split()] == ["serial_code"]
    # The target class isn't among the sources: the column stays, without a key.
    assert _row(device, "firmware_id") == ("unknown", "", False, False)
    assert not _fields(device)["firmware_id"].is_relation


def test_kotlin_sources_are_not_read(tmp_path: Path) -> None:
    _write(tmp_path, {
        "build.gradle.kts": 'dependencies { implementation("org.springframework.boot:spring-boot-starter-data-jpa") }',
        "src/main/kotlin/com/shop/Item.kt": "import jakarta.persistence.*\n\n@Entity\nclass Item(@Id val id: Long)\n",
    })
    assert _models(tmp_path) == {}


def test_app_name_avoids_taken_names(tmp_path: Path) -> None:
    _write(tmp_path, SHOP)
    pairs, files = scan_jpa_models(tmp_path, taken_names={"jpa"})
    assert {m.app_name for _, m in pairs} == {"jpa_2"}
    assert files >= 6
    assert scan_jpa_models(tmp_path, exclude_globs=["*/Customer.java"])[0]
    assert "Customer" not in {m.name for _, m in scan_jpa_models(tmp_path, exclude_globs=["*Customer.java"])[0]}


def test_scan_workspace_and_diagram(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, SHOP)
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    jpa = next(a for a in index.apps if a.name == "jpa")
    assert {m.orm for m in jpa.models} == {"jpa"}
    dbml = build_dbml(index)
    assert "Ref: jpa.PurchaseOrder.customer_id > jpa.Customer.id [delete: cascade]" in dbml
    assert main(["describe", "Customer", "--path", str(tmp_path)]) == 0
    assert '@Entity class Customer (table "customers")' in capsys.readouterr().out
    assert main(["describe", "customers_tags", "--path", str(tmp_path)]) == 0
    assert '@JoinTable "customers_tags" (Customer.tags)' in capsys.readouterr().out


# -- review of #502 ----------------------------------------------------------


def _java(package: str, body: str, imports: str = "import jakarta.persistence.*;\n") -> str:
    return f"package {package};\n\n{imports}\n{body}"


def test_normalized_model_names_do_not_collide(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        "src/main/java/a/b/Order.java": _java("a.b", "@Entity @Table(name = \"ab_orders\")\npublic class Order { @Id private Long id; }\n"),
        "src/main/java/c/Order.java": _java("c", "@Entity @Table(name = \"c_orders\")\npublic class Order { @Id private Long id; }\n"),
        "src/main/java/d/a_b_Order.java": _java("d", "@Entity\npublic class a_b_Order { @Id private Long id; }\n"),
    })
    names = [m.name for _, m in scan_jpa_models(tmp_path)[0]]
    assert len(names) == len(set(names)) == 3
    assert "a_b_Order" in names  # the class that is called that keeps the name


def test_access_on_one_field_of_a_property_entity(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Person.java": _java("com.shop", """@Entity
public class Person {
    private Long id;

    @Access(AccessType.FIELD)
    @Column(name = "display_name")
    private String name;

    @Id
    public Long getId() { return id; }

    @Transient
    public String getName() { return name; }
}
"""),
    })
    assert list(_fields(_models(tmp_path)["Person"])) == ["id", "display_name"]


DERIVED = {
    "pom.xml": HIBERNATE_POM,
    SRC + "AEvent.java": _java("com.shop", """@Entity
public class AEvent {
    @Id private Long id;

    @ManyToOne
    private ZProfile profile;
}
"""),
    SRC + "Account.java": _java("com.shop", "@Entity\npublic class Account { @Id private Long id; }\n"),
    SRC + "ZProfile.java": _java("com.shop", """@Entity
@Inheritance(strategy = InheritanceType.JOINED)
public class ZProfile {
    @Id
    @OneToOne
    private Account account;
}
"""),
    SRC + "ZPremium.java": _java("com.shop", "@Entity\npublic class ZPremium extends ZProfile { private int level; }\n"),
}


def test_derived_primary_key_is_ready_for_the_keys_that_point_at_it(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, DERIVED))
    assert list(_fields(models["ZProfile"])) == ["account_id"]
    assert _fk(models["AEvent"], "profile_account_id")[:2] == ("ZProfile", "ForeignKey")
    premium = models["ZPremium"]
    assert list(_fields(premium)) == ["account_id", "level"]
    assert _fk(premium, "account_id") == ("ZProfile", "OneToOneField", "NO_ACTION", ("account_id",), ("account_id",))


MAPS_ID_CHAIN = {
    "pom.xml": HIBERNATE_POM,
    SRC + "Account.java": _java("com.shop", "@Entity\npublic class Account { @Id private Long id; }\n"),
    SRC + "Detail.java": _java("com.shop", """@Entity
public class Detail {
    @Id private Long id;

    @MapsId
    @OneToOne
    @JoinColumn(name = "profile_ref")
    private Profile profile;
}
"""),
    SRC + "Profile.java": _java("com.shop", """@Entity
@Inheritance(strategy = InheritanceType.JOINED)
public class Profile {
    @Id private Long id;

    @MapsId
    @OneToOne
    @JoinColumn(name = "account_id")
    private Account account;
}
"""),
    SRC + "VipProfile.java": _java("com.shop", "@Entity\npublic class VipProfile extends Profile { private int tier; }\n"),
}


def test_maps_id_chains_use_the_final_key(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, MAPS_ID_CHAIN))
    assert list(_fields(models["Profile"])) == ["account_id"]
    assert list(_fields(models["Detail"])) == ["profile_ref"]
    assert _fk(models["Detail"], "profile_ref")[0] == "Profile"
    assert _fk(models["Detail"], "profile_ref")[3:] == (("profile_ref",), ("account_id",))


def test_joined_child_of_a_maps_id_root_uses_the_final_key(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, MAPS_ID_CHAIN))
    vip = models["VipProfile"]
    assert list(_fields(vip)) == ["account_id", "tier"]
    assert _fk(vip, "account_id")[0] == "Profile"
    assert _fk(vip, "account_id")[3:] == (("account_id",), ("account_id",))


EMBED_ACCESS = {
    "pom.xml": HIBERNATE_POM,
    SRC + "Address.java": _java("com.shop", """@Embeddable
public class Address {
    private String streetValue;

    public String getStreet() { return streetValue; }
    public void setStreet(String s) { streetValue = s; }
}
"""),
    SRC + "Shop.java": _java("com.shop", """@Entity
public class Shop {
    private Long id;
    private Address address;
    private java.util.Set<Address> branches;

    @Id
    public Long getId() { return id; }

    @Embedded
    public Address getAddress() { return address; }

    @ElementCollection
    public java.util.Set<Address> getBranches() { return branches; }
}
"""),
}


def test_embeddable_takes_the_access_of_its_entity(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, EMBED_ACCESS))
    assert list(_fields(models["Shop"])) == ["id", "street"]
    assert list(_fields(models["Shop_branches"])) == ["Shop_id", "street"]


def test_override_constants_resolve_where_the_override_is(tmp_path: Path) -> None:
    # ``CODE_COL`` is in scope in Country.java through its static import,
    # not in Coded.java, which declares the attribute.
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        "src/main/java/com/base/Coded.java": _java("com.base", """@MappedSuperclass
public abstract class Coded {
    @Id private Long id;
    private String code;
}
"""),
        SRC + "Columns.java": "package com.shop;\n\npublic final class Columns {\n"
                              "    public static final String CODE_COL = \"iso_code\";\n}\n",
        SRC + "Country.java": _java("com.shop", """@Entity
@AttributeOverride(name = "code", column = @Column(name = CODE_COL))
public class Country extends Coded {
}
""", "import jakarta.persistence.*;\nimport com.base.Coded;\nimport static com.shop.Columns.CODE_COL;\n"),
    })
    assert list(_fields(_models(tmp_path)["Country"])) == ["id", "iso_code"]


@pytest.mark.parametrize(
    ("join_table", "owner", "inverse"),
    [
        ("@JoinTable(inverseForeignKey = @ForeignKey(ConstraintMode.NO_CONSTRAINT))", "NO_ACTION", None),
        ("@JoinTable(foreignKey = @ForeignKey(ConstraintMode.NO_CONSTRAINT))", None, "NO_ACTION"),
        ("@JoinTable(joinColumns = @JoinColumn(foreignKey = @ForeignKey(ConstraintMode.NO_CONSTRAINT)))",
         None, "NO_ACTION"),
    ],
)
def test_join_table_constraints_per_side(tmp_path: Path, join_table: str, owner: str | None, inverse: str | None) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Tag.java": _java("com.shop", "@Entity\npublic class Tag { @Id private Long id; }\n"),
        SRC + "Post.java": _java("com.shop", f"""@Entity
public class Post {{
    @Id private Long id;

    @ManyToMany
    {join_table}
    private java.util.Set<Tag> tags;
}}
"""),
    })
    table = _models(tmp_path)["Post_Tag"]
    assert _fields(table)["Post_id"].on_delete == owner
    assert _fields(table)["tags_id"].on_delete == inverse


def test_collection_navigation_follows_a_renamed_table(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Tag.java": _java("com.shop", "@Entity\n@Table(schema = \"a\")\npublic class Tag { @Id private Long id; }\n"),
        SRC + "Item.java": _java("com.shop", """@Entity
public class Item {
    @Id private Long id;

    @ElementCollection
    @CollectionTable(name = "Tag", schema = "b")
    private java.util.Set<String> labels;
}
"""),
    })
    models = _models(tmp_path)
    assert models["Tag_join"].table_name == "b.Tag"
    nav = next(r for r in models["Item"].relationships if r.name == "labels")
    assert nav.target == "Tag_join"


def test_many_to_one_inside_an_embeddable_collection(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Role.java": _java("com.shop", "@Entity\npublic class Role { @Id private Long id; }\n"),
        SRC + "Assignment.java": _java("com.shop", """@Embeddable
public class Assignment {
    private String note;

    @ManyToOne
    @JoinColumn(name = "role_id")
    private Role role;
}
"""),
        SRC + "Member.java": _java("com.shop", """@Entity
public class Member {
    @Id private Long id;

    @ElementCollection
    private java.util.List<Assignment> assignments;
}
"""),
    })
    table = _models(tmp_path)["Member_assignments"]
    assert list(_fields(table)) == ["Member_id", "note", "role_id"]
    assert _fk(table, "role_id")[:3] == ("Role", "ForeignKey", "NO_ACTION")


@pytest.mark.parametrize(
    ("catalog", "script"),
    [
        ('[libraries]\norm-core = { module = "org.hibernate.orm:hibernate-core", version = "6.6.1.Final" }\n',
         "dependencies {\n    implementation(libs.orm.core)\n}\n"),
        ('[versions]\nboot = "3.5.0"\n[libraries]\nstarter_db = { group = "org.springframework.boot", '
         'name = "spring-boot-starter-data-jpa", version.ref = "boot" }\n',
         "dependencies {\n    implementation(libs.starter.db)\n}\n"),
        ('[libraries]\njpa-api = "jakarta.persistence:jakarta.persistence-api:3.1.0"\n'
         '[bundles]\npersistence = ["jpa-api"]\n',
         "dependencies {\n    implementation(libs.bundles.persistence)\n}\n"),
        ('[libraries] # persistence dependencies\norm-core = "org.hibernate.orm:hibernate-core:6.6.1.Final"\n',
         "dependencies {\n    implementation(libs.orm.core)\n}\n"),
    ],
)
def test_gradle_version_catalog(tmp_path: Path, catalog: str, script: str) -> None:
    _write(tmp_path, {
        "settings.gradle.kts": 'include(":app")\n',
        "gradle/libs.versions.toml": catalog,
        "app/build.gradle.kts": script,
        "app/src/main/java/com/shop/Thing.java": _java("com.shop", "@Entity\npublic class Thing { @Id private Long id; }\n"),
    })
    assert has_jpa_project(tmp_path)
    assert "Thing" in _models(tmp_path)


def test_unused_catalog_entries_do_not_count(tmp_path: Path) -> None:
    _write(tmp_path, {
        "settings.gradle": "include 'app'\n",
        "gradle/libs.versions.toml": '[libraries]\nhibernate = "org.hibernate.orm:hibernate-core:6.6.1.Final"\n'
                                     'slf4j = "org.slf4j:slf4j-api:2.0.0"\n',
        "app/build.gradle": "dependencies {\n    implementation libs.slf4j\n}\n",
    })
    assert not has_jpa_project(tmp_path)


def test_build_files_linked_from_outside_are_not_read(tmp_path: Path) -> None:
    outside = _write(tmp_path / "outside", {"pom.xml": HIBERNATE_POM, "build.gradle": "dependencies { implementation 'org.hibernate.orm:hibernate-core' }\n"})
    root = _write(tmp_path / "root", {"svc/src/main/java/com/shop/Thing.java": _java("com.shop", "@Entity\npublic class Thing { @Id private Long id; }\n")})
    (root / "gsvc").mkdir()
    try:
        (root / "svc" / "pom.xml").symlink_to(outside / "pom.xml")
        (root / "gsvc" / "build.gradle").symlink_to(outside / "build.gradle")
    except OSError:
        pytest.skip("symlinks are not available")
    assert not has_jpa_project(root)
    assert _models(root) == {}


def test_maven_modules_resolve_by_group_and_artifact(tmp_path: Path) -> None:
    def pom(group: str, artifact: str, deps: str = "") -> str:
        return (f"<project><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
                f"<dependencies>{deps}</dependencies></project>")

    def dep(group: str, artifact: str) -> str:
        return f"<dependency><groupId>{group}</groupId><artifactId>{artifact}</artifactId></dependency>"

    _write(tmp_path, {
        "a/core/pom.xml": pom("org.a", "core"),
        "z/core/pom.xml": pom("org.z", "core", dep("jakarta.persistence", "jakarta.persistence-api")),
        "app/pom.xml": pom("org.app", "app", dep("org.z", "core")),
        "app/src/main/java/com/shop/Thing.java": _java("com.shop", "@Entity\npublic class Thing { @Id private Long id; }\n"),
    })
    assert "Thing" in _models(tmp_path)


def test_access_on_a_field_keeps_its_mapping(tmp_path: Path) -> None:
    # Keycloak: ``@Id @Access(PROPERTY)`` on the field of a field-access entity.
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Realm.java": _java("com.shop", """@Entity
public class Realm {
    @Id
    @Column(name = "ID", length = 36)
    @Access(AccessType.PROPERTY)
    protected String id;

    private String name;

    public String getId() { return id; }
}
"""),
    })
    realm = _models(tmp_path)["Realm"]
    assert list(_fields(realm)) == ["ID", "name"]
    assert _row(realm, "ID")[3] is True


def test_joined_key_mapped_read_only_by_the_subclass(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Party.java": _java("com.shop", """@Entity
@Inheritance(strategy = InheritanceType.JOINED)
public class Party {
    @Id private Long id;
}
"""),
        SRC + "Person.java": _java("com.shop", """@Entity
public class Person extends Party {
    @Column(name = "id", insertable = false, updatable = false)
    private Long partyId;

    private String name;
}
"""),
    })
    person = _models(tmp_path)["Person"]
    assert list(_fields(person)) == ["id", "name"]
    assert _row(person, "id")[1:] == ("NOT NULL", False, True)
    assert _fk(person, "id")[0] == "Party"


def test_nested_embeddable_takes_the_access_of_the_embeddable_around_it(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Street.java": _java("com.shop", """@Embeddable
public class Street {
    private String name;

    @Column(name = "street_name")
    public String getName() { return name; }
    public void setName(String name) { this.name = name; }
}
"""),
        SRC + "Address.java": _java("com.shop", """@Embeddable
@Access(AccessType.PROPERTY)
public class Address {
    private Street street;

    public Street getStreet() { return street; }
    public void setStreet(Street street) { this.street = street; }
}
"""),
        SRC + "Shop.java": _java("com.shop", """@Entity
public class Shop {
    @Id private Long id;

    @Embedded private Address address;
}
"""),
    })
    assert list(_fields(_models(tmp_path)["Shop"])) == ["id", "street_name"]


def test_association_override_on_a_map_of_embeddables(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Role.java": _java("com.shop", "@Entity\npublic class Role { @Id private Long id; }\n"),
        SRC + "Assignment.java": _java("com.shop", """@Embeddable
public class Assignment {
    private String note;

    @ManyToOne
    @JoinColumn(name = "role_id")
    private Role role;
}
"""),
        SRC + "Member.java": _java("com.shop", """@Entity
public class Member {
    @Id private Long id;

    @ElementCollection
    @AssociationOverride(name = "value.role", joinColumns = @JoinColumn(name = "member_role_id"))
    private java.util.Map<String, Assignment> assignments;
}
"""),
    })
    table = _models(tmp_path)["Member_assignments"]
    assert "member_role_id" in _fields(table)
    assert "role_id" not in _fields(table)
    assert _fk(table, "member_role_id")[:3] == ("Role", "ForeignKey", "NO_ACTION")


def test_catalog_comments_keep_hashes_in_strings(tmp_path: Path) -> None:
    path = tmp_path / "libs.versions.toml"
    path.write_text(
        '[versions] # pinned\nrc = "1.0#rc" # not "this"\n'
        '[libraries] # persistence\nx = { module = "a:b", version.ref = "rc" } # the API\n'
        '[bundles]\nall = [\n    "x", # first\n    "y",\n]\n',
        encoding="utf-8",
    )
    catalog = _catalog(path, tmp_path)
    assert catalog["x"] == ["a:b:1.0#rc"]
    assert catalog["bundles.all"] == ["a:b:1.0#rc"]


def test_catalog_versions_after_libraries(tmp_path: Path) -> None:
    _write(tmp_path, {
        "settings.gradle.kts": 'include(":app")\n',
        "gradle/libs.versions.toml": (
            '[libraries]\norm-core = { module = "org.hibernate.orm:hibernate-core", version.ref = "orm" }\n'
            'starter-db = "org.springframework.boot:spring-boot-starter-data-jpa"\n'
            '[versions]\norm = "7.0.0.Final"\n'
        ),
        "app/build.gradle.kts": "dependencies {\n    implementation(libs.starter.db)\n    implementation(libs.orm.core)\n}\n",
        "app/src/main/java/com/shop/Place.java": _java(
            "com.shop", "@Entity\npublic class Place {\n    @Id private Long id;\n    private String address1Line;\n}\n"
        ),
    })
    assert "address1_line" in _fields(_models(tmp_path)["Place"])


def test_deeply_nested_type_arguments_are_read_in_linear_time(tmp_path: Path) -> None:
    # Type arguments used to come off one level per regex pass, so a field
    # typed 64,000 levels deep (a 128 KB file) held the scan for over a
    # minute. The bound is loose on purpose: the scan takes a fraction of a second.
    depth = 64_000
    nested = "x<" + "<" * depth + ">" * depth + ">"
    _write(tmp_path, {
        "pom.xml": SPRING_POM,
        SRC + "Probe.java": _java(
            "com.shop",
            f"@Entity\npublic class Probe {{\n    @Id private Long id;\n    private {nested} field;\n}}\n",
        ),
    })
    started = time.perf_counter()
    models = _models(tmp_path)
    assert time.perf_counter() - started < 10
    assert _row(models["Probe"], "id")[3] is True
    assert "field" in _fields(models["Probe"])


def test_catalog_aliases_count_by_what_they_resolve_to(tmp_path: Path) -> None:
    _write(tmp_path, {
        "settings.gradle.kts": 'include(":app")\n',
        "gradle/libs.versions.toml": '[libraries]\nhibernate-core = "com.example:utilities:1.0"\n',
        "app/build.gradle.kts": "dependencies {\n    implementation(libs.hibernate.core)\n}\n",
        "app/src/main/java/com/shop/Thing.java": _java("com.shop", "@Entity\npublic class Thing { @Id private Long id; }\n"),
    })
    assert not has_jpa_project(tmp_path)


def test_maven_dependency_group_from_a_local_property(tmp_path: Path) -> None:
    def pom(group: str, artifact: str, deps: str = "", properties: str = "") -> str:
        return (f"<project><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
                f"<properties>{properties}</properties><dependencies>{deps}</dependencies></project>")

    def dep(group: str, artifact: str) -> str:
        return f"<dependency><groupId>{group}</groupId><artifactId>{artifact}</artifactId></dependency>"

    _write(tmp_path, {
        "a/core/pom.xml": pom("org.a", "core", dep("jakarta.persistence", "jakarta.persistence-api")),
        "z/core/pom.xml": pom("org.z", "core"),
        "app/pom.xml": pom("org.app", "app", dep("${core.group}", "core"), "<core.group>org.a</core.group>"),
        "app/src/main/java/com/shop/Thing.java": _java("com.shop", "@Entity\npublic class Thing { @Id private Long id; }\n"),
    })
    assert "Thing" in _models(tmp_path)


def test_unique_column_of_a_composite_key_stays_unique(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "ItemKey.java": "package com.shop;\n\npublic class ItemKey implements java.io.Serializable {\n"
                              "    Long tenantId;\n    Long localId;\n}\n",
        SRC + "Item.java": _java("com.shop", """@Entity
@IdClass(ItemKey.class)
public class Item {
    @Id @Column(unique = true) private Long tenantId;
    @Id private Long localId;
}
"""),
        SRC + "Solo.java": _java("com.shop", "@Entity\npublic class Solo { @Id @Column(unique = true) private Long id; }\n"),
    })
    models = _models(tmp_path)
    assert _row(models["Item"], "tenantId")[1:] == ("NOT NULL UNIQUE", False, True)
    assert _row(models["Item"], "localId")[1:] == ("NOT NULL", False, True)
    assert _row(models["Solo"], "id")[1:] == ("NOT NULL", False, True)


def test_unique_flag_leaves_a_default_literal_alone(tmp_path: Path) -> None:
    # A default literal can hold the word UNIQUE: only the flags before
    # ``DEFAULT`` are read and changed, the literal is kept verbatim.
    imports = "import jakarta.persistence.*;\nimport org.hibernate.annotations.ColumnDefault;\n"
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Solo.java": _java("com.shop", """@Entity
public class Solo {
    @Id @Column(unique = true) @ColumnDefault("' UNIQUE  x'") private String id;
}
""", imports),
        SRC + "Tag.java": _java("com.shop", """@Entity
@Table(uniqueConstraints = @UniqueConstraint(columnNames = "code"))
public class Tag {
    @Id private Long id;
    @ColumnDefault("'a UNIQUE b'") private String code;
}
""", imports),
    })
    models = _models(tmp_path)
    assert _row(models["Solo"], "id")[1] == "NOT NULL DEFAULT ' UNIQUE  x'"
    assert _row(models["Tag"], "code")[1] == "UNIQUE DEFAULT 'a UNIQUE b'"


def test_joined_key_mapped_read_only_keeps_its_unique_constraint(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "PartyKey.java": _java("com.shop", """@Embeddable
public class PartyKey implements java.io.Serializable {
    private Long tenantId;
    private Long localId;
}
"""),
        SRC + "Party.java": _java("com.shop", """@Entity
@Inheritance(strategy = InheritanceType.JOINED)
public class Party {
    @EmbeddedId private PartyKey key;
}
"""),
        SRC + "Person.java": _java("com.shop", """@Entity
@Table(uniqueConstraints = @UniqueConstraint(columnNames = "tenantId"))
public class Person extends Party {
    @Column(name = "tenantId", insertable = false, updatable = false)
    private Long tenant;
}
"""),
    })
    person = _models(tmp_path)["Person"]
    assert list(_fields(person)) == ["tenantId", "localId"]
    assert _row(person, "tenantId")[1:] == ("NOT NULL UNIQUE", False, True)
    assert _row(person, "localId")[1:] == ("NOT NULL", False, True)


ASSIGNMENT = _java("com.shop", """@Embeddable
public class Assignment {
    private String note;

    @ManyToOne
    @JoinColumn(name = "role_id")
    private Role role;
}
""")
NO_CONSTRAINT = "foreignKey = @ForeignKey(ConstraintMode.NO_CONSTRAINT)"


@pytest.mark.parametrize(
    ("member", "model", "column"),
    [
        (f"""@Entity
public class Member {{
    @Id private Long id;

    @Embedded
    @AssociationOverride(name = "role", joinColumns = @JoinColumn(name = "member_role_id"), {NO_CONSTRAINT})
    private Assignment assignment;
}}
""", "Member", "member_role_id"),
        (f"""@Entity
@AssociationOverride(name = "assignment.role", {NO_CONSTRAINT})
public class Member {{
    @Id private Long id;

    @Embedded
    private Assignment assignment;
}}
""", "Member", "role_id"),
        (f"""@Entity
public class Member {{
    @Id private Long id;

    @ElementCollection
    @AssociationOverride(name = "value.role", joinColumns = @JoinColumn(name = "member_role_id"), {NO_CONSTRAINT})
    private java.util.Map<String, Assignment> assignments;
}}
""", "Member_assignments", "member_role_id"),
    ],
)
def test_association_override_without_a_constraint(tmp_path: Path, member: str, model: str, column: str) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Role.java": _java("com.shop", "@Entity\npublic class Role { @Id private Long id; }\n"),
        SRC + "Assignment.java": ASSIGNMENT,
        SRC + "Member.java": _java("com.shop", member),
    })
    assert _fk(_models(tmp_path)[model], column)[:3] == ("Role", "ForeignKey", None)


def test_bidirectional_owning_join_table_merges_without_phantom_join(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Role.java": _java("com.shop", """@Entity @Table(name = "ROLES")
public class Role {
    @Id @Column(name = "ROLE_ID") private Long id;

    @ManyToMany
    @JoinTable(name = "ROLE_PERM",
        joinColumns = @JoinColumn(name = "ROLE_ID"),
        inverseJoinColumns = @JoinColumn(name = "PERM_ID"))
    private java.util.Set<Permission> permissions;
}
"""),
        SRC + "Permission.java": _java("com.shop", """@Entity @Table(name = "PERMS")
public class Permission {
    @Id @Column(name = "PERM_ID") private Long id;

    @ManyToMany
    @JoinTable(name = "ROLE_PERM",
        joinColumns = @JoinColumn(name = "PERM_ID"),
        inverseJoinColumns = @JoinColumn(name = "ROLE_ID"))
    private java.util.Set<Role> roles;
}
"""),
    })
    models = _models(tmp_path)
    assert sorted(models) == ["Permission", "ROLE_PERM", "Role"]
    assert "ROLE_PERM_join" not in models
    assert sorted(_fields(models["ROLE_PERM"])) == ["PERM_ID", "ROLE_ID"]
    assert _fk(models["ROLE_PERM"], "ROLE_ID")[:2] == ("Role", "ForeignKey")
    assert _fk(models["ROLE_PERM"], "PERM_ID")[:2] == ("Permission", "ForeignKey")


def test_bidirectional_owning_join_table_merges_case_insensitively_and_adds_missing_columns(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Role.java": _java("com.shop", """@Entity @Table(name = "ROLES")
public class Role {
    @Id @Column(name = "ROLE_ID") private Long id;

    @ManyToMany
    @JoinTable(name = "role_perm",
        joinColumns = @JoinColumn(name = "ROLE_ID"),
        inverseJoinColumns = @JoinColumn(name = "PERM_ID"))
    private java.util.Set<Permission> permissions;
}
"""),
        SRC + "Permission.java": _java("com.shop", """@Entity @Table(name = "PERMS")
public class Permission {
    @Id @Column(name = "PERM_ID") private Long id;

    @ManyToMany
    @OrderColumn(name = "SORT_ORDER")
    @JoinTable(name = "ROLE_PERM",
        joinColumns = @JoinColumn(name = "PERM_ID"),
        inverseJoinColumns = @JoinColumn(name = "ROLE_ID"))
    private java.util.List<Role> roles;
}
"""),
    })
    models = _models(tmp_path)
    assert sorted(models) == ["Permission", "ROLE_PERM", "Role"]
    assert sorted(_fields(models["ROLE_PERM"])) == ["PERM_ID", "ROLE_ID", "SORT_ORDER"]


def test_merged_join_table_preserves_fk_metadata_primary_key_meta_and_case_sensitive_rels(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Role.java": _java("com.shop", """@Entity @Table(name = "ROLES")
public class Role {
    @Id @Column(name = "ROLE_ID") private Long id;
}
"""),
        SRC + "FirstEmbed.java": _java("com.shop", """@Embeddable
public class FirstEmbed {
    @Column(name = "REF_ID", nullable = false) private Long refId;
    @ManyToOne @JoinColumn(name = "ROLE_A_ID", nullable = false) private Role role;
}
"""),
        SRC + "SecondEmbed.java": _java("com.shop", """@Embeddable
public class SecondEmbed {
    @ManyToOne @JoinColumn(name = "REF_ID", nullable = false) private Role Role;
}
"""),
        SRC + "Holder.java": _java("com.shop", """@Entity @Table(name = "HOLDERS")
public class Holder {
    @Id @Column(name = "HOLDER_ID") private Long id;

    @ElementCollection
    @CollectionTable(name = "SHARED_ITEMS", joinColumns = @JoinColumn(name = "HOLDER_ID"))
    private java.util.Set<FirstEmbed> firsts;

    @ElementCollection
    @CollectionTable(name = "SHARED_ITEMS", joinColumns = @JoinColumn(name = "HOLDER_B_ID"))
    private java.util.Set<SecondEmbed> seconds;
}
"""),
    })
    models = _models(tmp_path)
    shared = models["SHARED_ITEMS"]
    assert _fk(shared, "REF_ID")[:2] == ("Role", "ForeignKey")
    rel_names = [r.name for r in shared.relationships]
    assert "role" in rel_names
    assert "Role" in rel_names
    pk_fields = [f.name for f in shared.fields if f.primary_key]
    assert pk_fields == ["HOLDER_ID", "REF_ID", "ROLE_A_ID", "HOLDER_B_ID"]
    assert shared.meta["primaryKey"] == "HOLDER_ID, REF_ID, ROLE_A_ID, HOLDER_B_ID"


def test_merged_join_table_normalizes_key_columns_and_promoted_pk_nullability(tmp_path: Path) -> None:
    _write(tmp_path, {
        "pom.xml": HIBERNATE_POM,
        SRC + "Role.java": _java("com.shop", """@Entity @Table(name = "ROLES")
public class Role {
    @Id @Column(name = "ROLE_ID") private Long id;
}
"""),
        SRC + "NullableEmbed.java": _java("com.shop", """@Embeddable
public class NullableEmbed {
    @Column(name = "ref_id") private Long refId;
    @Column(name = "note") private String note;
}
"""),
        SRC + "StrictEmbed.java": _java("com.shop", """@Embeddable
public class StrictEmbed {
    @ManyToOne @JoinColumn(name = "REF_ID", nullable = false) private Role role;
}
"""),
        SRC + "Holder.java": _java("com.shop", """@Entity @Table(name = "HOLDERS")
public class Holder {
    @Id @Column(name = "HOLDER_ID") private Long id;

    @ElementCollection
    @CollectionTable(name = "MIXED_ITEMS", joinColumns = @JoinColumn(name = "HOLDER_ID"))
    private java.util.Set<NullableEmbed> firsts;

    @ElementCollection
    @CollectionTable(name = "MIXED_ITEMS", joinColumns = @JoinColumn(name = "HOLDER_B_ID"))
    private java.util.Set<StrictEmbed> seconds;
}
"""),
    })
    models = _models(tmp_path)
    mixed = models["MIXED_ITEMS"]
    by_name = {f.name: f for f in mixed.fields}
    ref = by_name["ref_id"]
    assert ref.primary_key is True
    assert ref.nullable is False
    assert ref.args == "NOT NULL"
    assert ref.key_columns == ("ref_id",)
    note = by_name["note"]
    assert note.primary_key is False
    assert note.nullable is True
    assert "NOT NULL" not in note.args
    assert mixed.meta["primaryKey"] == "ref_id, HOLDER_B_ID"

