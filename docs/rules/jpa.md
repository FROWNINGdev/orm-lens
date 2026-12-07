# JPA entities (preview)

`scan`, `list`, `describe`, `hover` and `er` read JPA entities as well as Django, SQLAlchemy, Prisma, Drizzle, Rails, EF Core, TypeORM, Sequelize and GORM models, and so do the MCP tools `list_apps`, `list_models`, `describe_model`, `find_relations` and `er_diagram`. JPA keeps the schema in the Java classes, so the `@Entity` classes are read: their persistent fields (or getters), `@MappedSuperclass` bases, `@Embedded` values and relation fields, with the names Hibernate 6 gives tables and columns. They are read as text, with no JDK, no Maven or Gradle build and no database.

```bash
uvx orm-lens scan -f table          # every entity, join table and collection table
uvx orm-lens er -f mermaid          # ER diagram: mermaid, dbml, d2, plantuml or dot
uvx orm-lens describe PurchaseOrder # one entity: columns, keys and what each does on delete
```

The other commands don't read JPA yet, and neither does the VS Code extension. The Django analyses never see a JPA entity, and a Python relation never points at one.

## What is read

The `.java` files under `src/` of every Maven or Gradle module (`pom.xml`, `build.gradle`, `build.gradle.kts`, and the scripts next to them such as a `dependencies.gradle`) that depends on JPA: `jakarta.persistence` or `javax.persistence`, Hibernate, EclipseLink, OpenJPA or `spring-boot-starter-data-jpa`, directly or through another module of the workspace (a Maven parent, a dependency on a sibling artifact, a Gradle `project(':core')`). Test source sets (`src/test`, `src/it`, `src/testFixtures`, ...), `target`, `build`, `out`, `bin`, `node_modules`, hidden directories, files over 2 MB and anything that isn't a regular file are skipped. An annotation counts only when the file imports it from `jakarta.persistence` or `javax.persistence` (or writes it in full), and Hibernate's own (`@OnDelete`, `@NaturalId`, `@Formula`, `@ColumnDefault`, ...) only from `org.hibernate.annotations`; an `@Entity` of another package is not an entity. Types are resolved the way `javac` does: nested classes, imports, the same package, wildcard imports. Classes of the module without JPA imports (a base class, a constants holder) are read when an entity needs them, and `AbstractPersistable` and `AbstractAuditable` of Spring Data are known without their source.

The MCP server accepts a workspace when any supported project is found in it. When nothing else qualifies it, it looks for such a `pom.xml` or `build.gradle` at most four directories down; if yours is deeper, point `workspace_root` at a directory closer to it. The CLI has no limit.

**Tables** are the `@Entity` classes, named by `@Table(name)` (with `schema` in front, `billing.accounts`), else the entity name (`@Entity(name = "Writer")`, or the class name), as the naming strategy writes it (below). String constants are followed: `@Table(name = Tables.ORDERS)`, `"app_" + "orders"` and static imports. A model is listed under its class name, or under its full name (`com_shop_billing_Invoice`) when two entities share one.

- `@MappedSuperclass` bases add their columns to each entity below them, with type arguments filled in (`BaseEntity<Long>`), and show where they were declared.
- `SINGLE_TABLE` inheritance (the default) is one table for the hierarchy, with the discriminator column (`DTYPE String(31)`, or what `@DiscriminatorColumn` says) and the columns of every subclass. `JOINED` gives each subclass a table whose primary key is also a key to its parent's (`@PrimaryKeyJoinColumn` names it). `TABLE_PER_CLASS` gives each concrete class a table with all the inherited columns; an abstract root has none.
- `@Embedded` and `@EmbeddedId` values add their columns in place, recursively, with `@AttributeOverride` / `@AssociationOverride` (on the field or the entity, by path such as `address.city`).

**Columns** are the persistent attributes: the fields, or the getters when `@Id` is on a getter (`@Access` switches either way). `static` and `transient` fields, `@Transient`, `@Formula` and `@Any` leave an attribute out. The name is `@Column(name)`, else the attribute name. The type is the Java type (`String`, `Long`, `int`, `BigDecimal`, `Instant`, an enum's name, ...), with `length` (`String(100)`) or `precision` and `scale` (`BigDecimal(12, 2)`), or `columnDefinition` as written (`jsonb`), since the SQL type is the dialect's choice. `args` shows:

- `NOT NULL` for `nullable = false`, `@Basic(optional = false)`, a primitive (`int`, `boolean`), the primary key, and Bean Validation's `@NotNull`, `@NotEmpty` and `@NotBlank`, which Hibernate turns into `NOT NULL` too. In a `SINGLE_TABLE` subclass only an explicit `nullable = false` counts, as in Hibernate, since the other rows of the table leave that column empty.
- `UNIQUE` for `unique = true`, `@NaturalId`, or a `@Table` unique constraint or unique index on that column alone.
- `GENERATED IDENTITY` / `SEQUENCE` / `TABLE` / `AUTO` / `UUID` from `@GeneratedValue` and `@UuidGenerator`, `VERSION`, `LOB`, `ENUM(STRING)` or `ENUM(ORDINAL)` (unless an `@Convert` maps it), and `DEFAULT ...` from `@ColumnDefault`.

**Foreign keys** come from the relation fields:

- `@ManyToOne` and an owning `@OneToOne` put the key in the entity's table: `@JoinColumn(name)`, else `<property>_<referenced column>` (`customer_id`). `@JoinColumns` and `referencedColumnName` make a composite key, `@MapsId` and `@PrimaryKeyJoinColumn` make the key the primary key. It is `NOT NULL` with `optional = false`, `nullable = false` on the join column or `@NotNull`. A one-to-one key is unique, as Hibernate 6.2 and later make it, and is shown as a `OneToOneField`.
- `mappedBy` is the other side, which holds the key, so it adds no column.
- `@OneToMany` with `@JoinColumn` puts the key in the target's table (`cart_ref` on `CartItem`; without a name, `<property>_<owner key>`).
- An owning `@ManyToMany`, and a `@OneToMany` with neither `mappedBy` nor `@JoinColumn`, add the join table as a model: `@JoinTable(name, joinColumns, inverseJoinColumns)`, else JPA's names. The table is `<owner entity>_<target entity>` (`Writer_Book`), or `<owner table>_<property>` (`customers_tags`) under Spring Boot. The owner's key is named after the property on the other side (`authors_authorId`), or after the owning entity when there is none (`Writer_authorId`); the target's is `<property>_<target key>` (`books_id`). A one-to-many join table holds each target once, so that key is unique. A join table whose name a model already has is listed as `<table>_join`.
- `@ElementCollection` adds its table as a model: `@CollectionTable`, else `<Entity>_<property>`, with the owner's key and the value's column (`@Column`, else the property name), or the columns of an `@Embeddable` value. An `@OrderColumn` list (`<property>_ORDER`) and a map key (`@MapKeyColumn`, else `<property>_KEY`) are part of the primary key, as are the value columns of a set when none of them can be null; a plain list (a bag) has no primary key.
- `@ForeignKey(ConstraintMode.NO_CONSTRAINT)` and Hibernate's `@NotFound` make no constraint, so the key has no delete policy. When the target class isn't among the sources read (a module that isn't in the workspace), the columns its `@JoinColumn` names are kept, typed `unknown`, without a key.

The key column takes the type of the column it points at.

**Delete policy** is Hibernate's `@OnDelete(action = ...)`: `CASCADE`, `SET_NULL`, `SET_DEFAULT`, `RESTRICT`, and `NO_ACTION` without it, since Hibernate then writes no `ON DELETE`. On a `@OneToMany(mappedBy = ...)` it is the policy of the key on the other side (`Comment.post_id` for `Post.comments`). `cascade = CascadeType.ALL` and `orphanRemoval` are what the `EntityManager` does to loaded objects, not what the database does, so they are not a delete policy: they are listed in the model's `meta.ormCascade` (`orders: ALL, orphanRemoval`).

**Naming.** Without Spring Boot, Hibernate's defaults apply: `ImplicitNamingStrategyJpaCompliantImpl` and `PhysicalNamingStrategyStandardImpl`, so names stay as written in Java (`LineItem`, `itemId`). In a module that depends on `spring-boot-starter-data-jpa`, Spring Boot's defaults apply: `SpringImplicitNamingStrategy` and `CamelCaseToUnderscoresNamingStrategy`, so `LineItem` is `line_item` and `itemId` is `item_id`, explicit names included. With Spring Boot 4 or Hibernate 7 in the build the physical strategy is `PhysicalNamingStrategySnakeCaseImpl`, which differs in two ways: a digit counts as a lower-case letter (`address1Line` → `address1_line`, not `address1line`), and a quoted name (`` "`PlaceList`" ``) keeps its case. A strategy named in `application*.properties` / `.yml`, `persistence.xml`, `hibernate.cfg.xml` or `hibernate.properties` (`spring.jpa.hibernate.naming.physical-strategy`, `hibernate.physical_naming_strategy` and the `implicit` ones), or one of Hibernate's physical strategies named in Java code, replaces the default; an application that builds its own `LocalContainerEntityManagerFactoryBean` gets Hibernate's defaults, not Spring Boot's. A module built with EclipseLink or OpenJPA keeps the names as written. Each model says which strategy named it in `meta.namingStrategy`.

## Limits

- Kotlin entities (`.kt`) are not read, nor are mappings in `orm.xml` or `hbm.xml`.
- A naming strategy of the project's own can't be applied: its models are named by the default strategy, and `meta.namingStrategy` says `com.shop.MyStrategy (not read; names as ...)`.
- Settings that come from elsewhere at run time (environment variables, a Spring profile, a config server) are not read; neither is which `application-<profile>` file wins when they disagree.
- The Hibernate version is taken from the build files (a Spring Boot 4 parent, a `hibernate-core` 7 version); one set through a BOM or a version catalog is not seen, and such a project is named by Hibernate 6's `CamelCaseToUnderscoresNamingStrategy`, which differs from 7's only for digits.
- `@SecondaryTable`, `@JoinFormula`, `@Where` / `@SQLRestriction`, `@Subselect` and `@Immutable` views, `@TenantId`, `@SoftDelete` and Envers audit tables are not read: a `@Subselect` entity is shown as a table.
- `@Embedded` values of one type used twice need `@AttributeOverride` for every column, as Hibernate requires; component-path naming (`ImplicitNamingStrategyComponentPathImpl`) is not applied.
- Columns the database has and the mapping doesn't (legacy columns, ones a migration adds for native queries) are not shown, and keys the database declares on columns the entities map as plain ids (`Long ownerId` instead of `@ManyToOne Owner owner`) are not keys here.

## Apps

All the entities of a workspace are one app, `jpa` (`jpa_2` if another app already has that name), since they usually share one database and refer to each other across modules. The grouping is by workspace, not a sign of one database. `orm-lens scan --format json` marks them with `"orm": "jpa"` and adds `tableName`. Django models serialize exactly as before.

## How it was checked

The entities of Spring PetClinic, the JHipster sample app, eladmin, Keycloak, ThingsBoard and Apache Fineract were read and compared, table by table, with the schema each project builds itself: `schema.sql`, the Liquibase changelogs (followed through `include`, `includeAll`, preconditions and renames) or the SQL files. Of 488 tables in those schemas, 446 have an entity and all 446 were found; the rest have no JPA entity (Spring Batch tables, two Spring Data JDBC classes, which aren't JPA, tables of modules that weren't checked out, a test-only entity). In the matched tables 4139 of 4197 columns were found; the 58 others are not mapped by any entity (legacy columns such as Keycloak's `REALM.SOCIAL`). Of 579 foreign keys in those schemas, 384 were found; every one of the other 195 sits on a column the entity maps as a plain value (ThingsBoard keeps all its relations as `UUID` columns) or doesn't map, except one column Fineract's schema gives two keys, of which the entity maps one. The mappings also declare 63 keys the schemas don't create (eladmin's dump has no keys at all). Shopizer (88 tables, 154 foreign keys) has no schema file and was read for errors only. A workspace without a JPA module gets no `jpa` app, and the existing tests, golden snapshots included, pass unchanged.
