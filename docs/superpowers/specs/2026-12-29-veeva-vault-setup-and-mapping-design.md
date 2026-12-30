# Veeva Vault setup inspection and assisted mapping

Extends the [Vault connector](2026-12-27-veeva-vault-connector-design.md). A person can see how
a Vault is really configured, and match a Study to it with suggestions from that setup.

**Status: experimental**, like the connector. Built from Veeva's v26.3 API reference and tested
against a simulated Vault only.

## Decisions

| Topic | Decision | Why |
| --- | --- | --- |
| Vault access | Read-only | Configuration belongs to the CTMS team. |
| Suggestions | Fixed, explainable rules with a stated reason | A person must be able to judge each one. |
| Applying them | Only after a person accepts. Setup alone uses a single standard field or same label. | A wrong field sends wrong clinical data. |
| One editor | `MappingEditor` serves setup, `map` and the terminal UI | The same rules and checks everywhere. |
| Match results | Reuse the sync's own name matching | The review must agree with what a sync does. |
| Missing permissions | Object types, permissions and picklists are optional to read | Integration users are often restricted. |

## Behavior

1. `imednet veeva inspect` lists objects, fields, types, choices, references and access. It works
   before setup when given a Vault address, and saves a CSV data dictionary.
2. `imednet veeva map` reviews fields, fixed values, statuses, Sites and intervals. Each is
   `fix`, `review`, `ok` or `unused`. `--edit` asks, and `--set`, `--constant` and `--remove`
   are for scripts. All changes are checked against the Vault before anything is saved.
3. `setup` finds the Subject and Visit objects, replaces a missing default field when there is
   one clear match, and offers the rest.
4. In the terminal UI, `m` in the sync screen opens the same review. `f` lists Vault fields.
5. `check` also uses object types: fields a type requires, and mapped fields it does not use.

## Out of scope

Changing Vault configuration, mapping iMednet Form data, mapping further Vault objects, and
documents.

## Acceptance

- No inspect or map command sends a write request to Vault.
- An invalid option leaves the mapping file unchanged.
- An item in state `fix` corresponds to rows a sync would block or a mapping it would refuse.
- Everything works with `--simulation`.

## Sources

Vault API v26.3: [object collection](https://general.veevavault.dev/vault-api/api-reference/26.3/vault-objects/retrieve-object-collection/),
[object metadata](https://general.veevavault.dev/vault-api/api-reference/26.3/vault-objects/retrieve-object-metadata/),
[object types](https://general.veevavault.dev/vault-api/api-reference/26.3/vault-objects/object-types/retrieve-details-from-all-object-types/),
[picklist values](https://general.veevavault.dev/vault-api/api-reference/26.3/picklists/retrieve-picklist-values/) and
[user permissions](https://general.veevavault.dev/vault-api/api-reference/26.3/users/retrieve-my-user-permissions/).
