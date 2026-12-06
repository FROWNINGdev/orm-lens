# Referencia de reglas

Esta sección contiene el índice en español de las reglas de ORM Lens. Cada código `DOL` identifica una comprobación estática que la extensión de VS Code ejecuta mientras escribes código.

Esta traducción cubre las familias de reglas de queryset (`DOL001`–`DOL008`) y de modelo (`DOL011`–`DOL015`). Para el resto de las reglas, consulta la [referencia completa en inglés](../../../rules/README.md).

## Reglas de queryset

| Código | Regla | Categoría | Severidad predeterminada | Aplicabilidad |
|---|---|---|---|---|
| [DOL001](DOL001.md) | Preferir `.exists()` a `.count() > 0` | queryset | info | safe |
| [DOL002](DOL002.md) | Preferir `not .exists()` a `.count() == 0` | queryset | info | safe |
| [DOL003](DOL003.md) | Preferir `not .exists()` a `.first() is None` | queryset | info | safe |
| [DOL004](DOL004.md) | Preferir `.exists()` a `.first() is not None` | queryset | info | safe |
| [DOL005](DOL005.md) | Considerar `Q(...)` en lugar de la cadena `.filter().exclude()` | queryset | hint | suggestion |
| [DOL006](DOL006.md) | Quitar `list()` alrededor de un QuerySet en un bucle for | queryset | info | suggestion |
| [DOL007](DOL007.md) | Posible N+1: acceso a un atributo dentro de un bucle for | queryset | warning | unsafe |
| [DOL008](DOL008.md) | El nombre de un campo en un lookup parece mal escrito | correctness | warning | suggestion |

## Reglas de modelo

| Código | Regla | Categoría | Severidad predeterminada | Aplicabilidad |
|---|---|---|---|---|
| [DOL011](DOL011.md) | `null=True` en `CharField`/`TextField` | model | warning | suggestion |
| [DOL012](DOL012.md) | Modelo sin método `__str__` | model | info | suggestion |
| [DOL013](DOL013.md) | `ForeignKey` o `OneToOneField` sin `on_delete` | model | error | suggestion |
| [DOL014](DOL014.md) | `CharField` sin `max_length` | model | error | suggestion |
| [DOL015](DOL015.md) | `max_length` en `TextField` no tiene efecto en la BD | model | hint | suggestion |
