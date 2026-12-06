# Referencia de reglas

Esta sección contiene el índice en español de las reglas de queryset de ORM Lens. Cada código `DOL` identifica una comprobación estática que la extensión de VS Code ejecuta mientras escribes código.

Esta traducción cubre la familia de reglas de queryset (`DOL001`–`DOL008`). Para el resto de las reglas, consulta la [referencia completa en inglés](../../../rules/README.md).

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
