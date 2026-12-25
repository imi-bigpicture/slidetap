//    Copyright 2026 SECTRA AB
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.

import {
  Alert,
  Box,
  Button,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  LinearProgress,
  Stack,
  Tooltip,
  Typography,
} from '@mui/material'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState, type ReactElement } from 'react'
import { ChangeGroup } from 'src/components/item/selection_preview'
import SelectionTreeDialog from 'src/components/item/selection_tree_dialog'
import { BasicDataTable } from 'src/components/table/basic_data_table'
import { useError } from 'src/contexts/error/error_context'
import { usePseudonym } from 'src/contexts/pseudonym/pseudonym_context'
import { useSchemaContext } from 'src/contexts/schema/schema_context'
import { Action } from 'src/models/action'
import type { Batch } from 'src/models/batch'
import type {
  ConflictedSearchResult,
  DeletedItemInOtherBatch,
} from 'src/models/item_select'
import { getDisplayIdentifier } from 'src/models/pseudonym'
import batchApi from 'src/services/api/batch.api'
import { queryKeys } from 'src/services/query_keys'

interface ConflictsTableProps {
  batch: Batch
  conflicts: ConflictedSearchResult[]
  canDecide: boolean
}

/** A search result in a row of the table, by the item found for it. */
type ConflictRow = ConflictedSearchResult & { uid: string }

/** A restore or delete asked for, waiting to be confirmed. */
interface Decision {
  searchResults: ConflictedSearchResult[]
  restore: boolean
  /** Called once the decision is made, to clear the rows ticked for it. */
  onDecided?: () => void
}

/** The batch's search results whose items depend on items deleted in other
 * batches, each to be restored or deleted.
 *
 * Restored, the deleted items a search result depends on are restored, with
 * the items that depend on them, which resolves every search result that
 * depends on them. One that nothing in the project in its own batch depends
 * on is moved into this batch, as is a frozen one, deleted before its batch
 * processed images, which can not change in that batch. Deleted, the search
 * result is deleted as in Curate, with the same dialog, and what it depended
 * on stays deleted. An item of the batch it leaves depending on a deleted item
 * is then listed on its own. Decided, a search result is no longer listed. */
export default function ConflictsTable({
  batch,
  conflicts,
  canDecide,
}: ConflictsTableProps): ReactElement {
  const schemaNames = useSchemaNames()
  const { pseudonymMode } = usePseudonym()
  const { showError } = useError()
  const queryClient = useQueryClient()
  const [decision, setDecision] = useState<Decision | null>(null)

  if (conflicts.length === 0) {
    return <Typography sx={{ p: 2 }}>No conflicts.</Typography>
  }
  const enabled = (): boolean => canDecide && decision === null
  const rows: ConflictRow[] = conflicts.map((conflict) => ({
    ...conflict,
    uid: conflict.itemUid,
  }))

  return (
    <>
      <BasicDataTable<ConflictRow>
        columns={[
          {
            id: 'identifier',
            header: 'Search result',
            filter: { variant: 'text' },
            accessorKey: 'identifier',
            Cell: ({ row }) =>
              row.searchResult ? (
                row.identifier
              ) : (
                <Tooltip title="Not a search result: an item of this batch under none of them, such as one left when the search result that brought it was deleted.">
                  <span>{`${row.identifier} (not a search result)`}</span>
                </Tooltip>
              ),
          },
          {
            id: 'dependsOn',
            header: 'Depends on deleted items',
            filter: { variant: 'text' },
            accessorFn: (row) =>
              row.dependsOn
                .map((item) => describeWhere(item, schemaNames, pseudonymMode))
                .join(', '),
            Cell: ({ row }) => (
              <Box sx={{ display: 'flex', gap: 0.5, flexWrap: 'wrap' }}>
                {row.dependsOn.map((item) => (
                  <Tooltip
                    key={item.uid}
                    title={`Deleted in batch ${item.batchName}${
                      item.frozen ? ' and frozen there' : ''
                    }.${
                      item.movesWhenRestored
                        ? ' Restored, it moves into this batch.'
                        : ` Restored, it stays in batch ${item.batchName}, which still depends on it.`
                    }`}
                  >
                    <Chip
                      size="small"
                      color="warning"
                      variant="outlined"
                      label={describeWhere(item, schemaNames, pseudonymMode)}
                    />
                  </Tooltip>
                ))}
              </Box>
            ),
            grow: true,
          },
        ]}
        data={rows}
        density="compact"
        rowsSelectable
        actions={[
          {
            action: Action.RESTORE,
            onAction: (row) => setDecision({ searchResults: [row], restore: true }),
            enabled,
          },
          {
            action: Action.DELETE,
            onAction: (row) => setDecision({ searchResults: [row], restore: false }),
            enabled,
          },
        ]}
        topBarActions={({ selectedRows, clearSelection }) => [
          <Button
            key="restore"
            disabled={selectedRows.length === 0 || !enabled()}
            onClick={() =>
              setDecision({
                searchResults: selectedRows,
                restore: true,
                onDecided: clearSelection,
              })
            }
          >
            Restore
          </Button>,
          <Button
            key="delete"
            disabled={selectedRows.length === 0 || !enabled()}
            onClick={() =>
              setDecision({
                searchResults: selectedRows,
                restore: false,
                onDecided: clearSelection,
              })
            }
          >
            Delete
          </Button>,
        ]}
      />
      {decision !== null && decision.restore && (
        <ConfirmRestoreDialog
          batch={batch}
          conflicts={conflicts}
          decision={decision}
          onClose={() => setDecision(null)}
        />
      )}
      {decision !== null && !decision.restore && (
        <SelectionTreeDialog
          itemUids={decision.searchResults.map((searchResult) => searchResult.itemUid)}
          select={false}
          subject={
            decision.searchResults.length === 1
              ? decision.searchResults[0].identifier
              : `${decision.searchResults.length} search results`
          }
          onClose={() => setDecision(null)}
          onApplied={() => {
            void queryClient.invalidateQueries({
              queryKey: queryKeys.batch.conflicts(batch.uid),
            })
            void queryClient.invalidateQueries({
              queryKey: queryKeys.batch.validation(batch.uid),
            })
            void queryClient.invalidateQueries({ queryKey: queryKeys.item.all })
            decision.onDecided?.()
          }}
          onError={(error) => showError('Failed to delete the search results', error)}
        />
      )}
    </>
  )
}

/** The display name of each item schema, by uid. */
function useSchemaNames(): Map<string, string> {
  const schema = useSchemaContext()
  return new Map(
    [
      ...Object.values(schema.samples),
      ...Object.values(schema.images),
      ...Object.values(schema.observations),
      ...Object.values(schema.annotations),
    ].map((itemSchema) => [itemSchema.uid, itemSchema.displayName]),
  )
}

/** A deleted item as "FBPJTENLFA (Patient)". */
function describe(
  item: DeletedItemInOtherBatch,
  schemaNames: Map<string, string>,
  pseudonymMode: boolean,
): string {
  return `${getDisplayIdentifier(item, pseudonymMode)} (${
    schemaNames.get(item.schemaUid) ?? 'item'
  })`
}

/** A deleted item with where it was deleted, as "FBPJTENLFA (Patient), in
 * batch Default, frozen". */
function describeWhere(
  item: DeletedItemInOtherBatch,
  schemaNames: Map<string, string>,
  pseudonymMode: boolean,
): string {
  return `${describe(item, schemaNames, pseudonymMode)}, in batch ${item.batchName}${
    item.frozen ? ', frozen' : ''
  }`
}

/** A list of names as "A", "A and B" or "A, B and C". */
function listNames(names: string[]): string {
  if (names.length <= 1) {
    return names.join('')
  }
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
}

interface ConfirmRestoreDialogProps {
  batch: Batch
  conflicts: ConflictedSearchResult[]
  decision: Decision
  onClose: () => void
}

/** Asks before restoring what search results in conflict depend on, with
 * what restoring would change, worked out by a dry run. */
function ConfirmRestoreDialog({
  batch,
  conflicts,
  decision,
  onClose,
}: ConfirmRestoreDialogProps): ReactElement {
  const schemaNames = useSchemaNames()
  const { pseudonymMode } = usePseudonym()
  const { showError } = useError()
  const queryClient = useQueryClient()
  const itemUids = decision.searchResults.map((searchResult) => searchResult.itemUid)

  const previewQuery = useQuery({
    // Not under the list's key: restoring refetches the list, and the search
    // results restored can no longer be asked about.
    queryKey: ['conflictsDryRun', batch.uid, itemUids],
    queryFn: async () =>
      await batchApi.restoreDeletedDependencies(batch.uid, { itemUids, dryRun: true }),
    staleTime: 0,
    gcTime: 0,
  })

  const restoreMutation = useMutation({
    mutationFn: () => batchApi.restoreDeletedDependencies(batch.uid, { itemUids }),
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.batch.conflicts(batch.uid),
      })
      void queryClient.invalidateQueries({
        queryKey: queryKeys.batch.validation(batch.uid),
      })
      void queryClient.invalidateQueries({ queryKey: queryKeys.item.all })
      decision.onDecided?.()
      onClose()
    },
    onError: (error) => {
      showError('Failed to restore the search results', error)
    },
  })

  const named = new Set(itemUids)
  const dependedOn = [
    ...new Map(
      decision.searchResults
        .flatMap((searchResult) => searchResult.dependsOn)
        .map((item) => [item.uid, item]),
    ).values(),
  ]
  const dependedOnUids = new Set(dependedOn.map((item) => item.uid))
  // The other search results that depend on the same deleted items, resolved
  // with them.
  const alsoDepending = conflicts
    .filter(
      (conflict) =>
        !named.has(conflict.itemUid) &&
        conflict.dependsOn.some((item) => dependedOnUids.has(item.uid)),
    )
    .map((conflict) => conflict.identifier)
  const moving = dependedOn.filter((item) => item.movesWhenRestored)
  const staying = dependedOn.filter((item) => !item.movesWhenRestored)
  const dependedOnNames = listNames(
    dependedOn.map((item) => describe(item, schemaNames, pseudonymMode)),
  )
  const preview = previewQuery.data
  const restored = (preview?.changed ?? []).filter((change) => change.selected)
  const searchResultCount = decision.searchResults.length

  return (
    <Dialog open onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>{`Restore ${searchResultCount} search result${
        searchResultCount === 1 ? '' : 's'
      }?`}</DialogTitle>
      <DialogContent dividers>
        <Stack spacing={2}>
          <Stack direction="row" spacing={0.5} sx={{ flexWrap: 'wrap', gap: 0.5 }}>
            {decision.searchResults.map((searchResult) => (
              <Chip
                key={searchResult.itemUid}
                size="small"
                variant="outlined"
                label={searchResult.identifier}
              />
            ))}
          </Stack>
          <Typography variant="body2">
            {`${dependedOnNames} will be restored, with the items that depend on ${
              dependedOn.length === 1 ? 'it' : 'them'
            }.`}
          </Typography>
          {moving.length > 0 && (
            <Alert severity="info" variant="outlined">
              {`${listNames(
                moving.map((item) => getDisplayIdentifier(item, pseudonymMode)),
              )} will move into batch ${batch.name}, as nothing else in ${
                moving.length === 1 ? 'its' : 'their'
              } own batch depends on ${moving.length === 1 ? 'it' : 'them'}.`}
            </Alert>
          )}
          {staying.length > 0 && (
            <Typography variant="body2">
              {`${listNames(
                staying.map(
                  (item) =>
                    `${getDisplayIdentifier(item, pseudonymMode)} (batch ${item.batchName})`,
                ),
              )} will stay in ${
                staying.length === 1 ? 'its' : 'their'
              } own batch, which still depends on ${staying.length === 1 ? 'it' : 'them'}.`}
            </Typography>
          )}
          {alsoDepending.length > 0 && (
            <Typography variant="body2">
              {`This will also resolve ${listNames(alsoDepending)}, which ${
                alsoDepending.length === 1 ? 'depends' : 'depend'
              } on the same items.`}
            </Typography>
          )}
          {previewQuery.isLoading && <LinearProgress />}
          {previewQuery.isError && (
            <Alert severity="error">Could not work out what this would change.</Alert>
          )}
          {preview !== undefined &&
            (restored.length > 0 ? (
              <ChangeGroup title="To be restored" changes={restored} color="default" />
            ) : (
              <Typography variant="body2">Nothing else will be restored.</Typography>
            ))}
          {preview !== undefined && (
            <ChangeGroup
              title="Will stay deleted, as deleted on their own in Curate"
              changes={preview.keptOut}
              color="default"
            />
          )}
          {preview !== undefined && (
            <ChangeGroup
              title="Will not be valid afterwards"
              changes={preview.leftInvalid}
              color="warning"
            />
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button
          variant="contained"
          disabled={preview === undefined || restoreMutation.isPending}
          onClick={() => restoreMutation.mutate()}
        >
          Restore
        </Button>
      </DialogActions>
    </Dialog>
  )
}
