//    Copyright 2024 SECTRA AB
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

import { Block, Refresh } from '@mui/icons-material'
import { Box, Chip, IconButton, Tooltip } from '@mui/material'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  DataTableView,
  useDataTable,
  type ColumnDef,
} from 'src/components/table/data_table'
import { useMemo, type ReactElement } from 'react'
import {
  MetadataImportStatus,
  MetadataImportStatusColors,
  MetadataImportStatusStrings,
} from 'src/models/metadata_import_status'
import type { MetadataSearchItem } from 'src/models/metadata_search_item'
import type { ConflictedSearchResult } from 'src/models/item_select'
import { getDisplayIdentifier } from 'src/models/pseudonym'
import { usePseudonym } from 'src/contexts/pseudonym/pseudonym_context'
import metadataSearchApi from 'src/services/api/metadata_search_api'

interface MetadataSearchItemsTableProps {
  batchUid: string
  /** The search results that depend on items deleted in other batches, each
   * shown with the items it depends on. */
  conflicts?: ConflictedSearchResult[]
  onShowConflicts?: () => void
}

export const SEARCH_ITEMS_QUERY_KEY = (batchUid: string) =>
  ['metadataSearchItems', batchUid] as const

const SUPPORTS_RETRY_QUERY_KEY = ['metadataSearchSupportsRetry'] as const

function MetadataSearchItemsTable({
  batchUid,
  conflicts,
  onShowConflicts,
}: MetadataSearchItemsTableProps): ReactElement {
  const queryClient = useQueryClient()
  const { pseudonymMode } = usePseudonym()

  // Each search result, as it was searched for, with the items it depends on
  // that are deleted in other batches.
  const conflictsBySearchResult = useMemo(
    () =>
      new Map((conflicts ?? []).map((conflict) => [conflict.identifier, conflict.dependsOn])),
    [conflicts],
  )

  const supportsRetryQuery = useQuery({
    queryKey: SUPPORTS_RETRY_QUERY_KEY,
    queryFn: () => metadataSearchApi.supportsRetry(),
  })
  const supportsRetry = supportsRetryQuery.data ?? false

  const itemsQuery = useQuery({
    queryKey: SEARCH_ITEMS_QUERY_KEY(batchUid),
    queryFn: () => metadataSearchApi.listForBatch(batchUid),
    refetchInterval: (query) => {
      const data = query.state.data as MetadataSearchItem[] | undefined
      // Nothing listed yet is not the same as nothing to list: parsing the
      // search document is what creates the rows, and it is running while this
      // is on screen. Asked for again, more slowly, until the first row lands.
      if (data === undefined || data.length === 0) {
        return 5000
      }
      const hasInflight = data.some(
        (item) => item.status === MetadataImportStatus.NOT_STARTED,
      )
      return hasInflight ? 2000 : false
    },
  })

  const invalidate = (): void => {
    queryClient.invalidateQueries({
      queryKey: SEARCH_ITEMS_QUERY_KEY(batchUid),
    })
  }
  const retryMutation = useMutation({
    mutationFn: (uid: string) => metadataSearchApi.retry(uid),
    onSuccess: invalidate,
  })
  const excludeMutation = useMutation({
    mutationFn: (uid: string) => metadataSearchApi.exclude(uid),
    onSuccess: invalidate,
  })

  // Built once per set of inputs. A fresh array on every render makes
  // TanStack discard every column object and the caches on it.
  const columns = useMemo<Array<ColumnDef<MetadataSearchItem>>>(
    () => [
      {
        id: 'identifier',
        filter: { variant: 'text' },
        header: 'Identifier',
        accessorKey: 'identifier',
      },
      {
        id: 'status',
        header: 'Status',
        accessorKey: 'status',
        size: 100,
        filter: {
          variant: 'multi-select',
          options: [
            MetadataImportStatus.NOT_STARTED,
            MetadataImportStatus.FAILED,
            MetadataImportStatus.COMPLETE,
          ].map((status) => ({
            label: MetadataImportStatusStrings[status],
            value: status.toString(),
          })),
        },
        Cell: ({ row }) => {
          const item = row
          const chip = (
            <Chip
              size="small"
              label={MetadataImportStatusStrings[item.status]}
              color={MetadataImportStatusColors[item.status]}
            />
          )
          if (item.status === MetadataImportStatus.FAILED && item.message != null) {
            return <Tooltip title={item.message}>{chip}</Tooltip>
          }
          return chip
        },
      },
      {
        id: 'conflicts',
        header: 'Conflicts',
        filter: { variant: 'text' },
        accessorFn: (item) =>
          (conflictsBySearchResult.get(item.identifier) ?? [])
            .map((conflict) => getDisplayIdentifier(conflict, pseudonymMode))
            .join(', '),
        Cell: ({ row }) => (
          <Box sx={{ display: 'flex', gap: 0.5, flexWrap: 'wrap' }}>
            {(conflictsBySearchResult.get(row.identifier) ?? []).map((conflict) => (
              <Tooltip
                key={conflict.uid}
                title={`Depends on ${getDisplayIdentifier(conflict, pseudonymMode)}, deleted in batch ${conflict.batchName}${conflict.frozen ? ' and frozen' : ''}`}
              >
                <Chip
                  size="small"
                  color="warning"
                  variant="outlined"
                  label={getDisplayIdentifier(conflict, pseudonymMode)}
                  onClick={onShowConflicts}
                />
              </Tooltip>
            ))}
          </Box>
        ),
      },
      {
        id: 'message',
        filter: { variant: 'text' },
        header: 'Message',
        accessorKey: 'message',
      },
      {
        id: 'retryCount',
        filter: { variant: 'text' },
        header: 'Retries',
        accessorKey: 'retryCount',
        size: 80,
      },
      {
        id: 'attemptedAt',
        filter: { variant: 'text' },
        header: 'Attempted at',
        accessorKey: 'attemptedAt',
        Cell: ({ value }) => {
          const at = value as string | null | undefined
          return at != null && at !== '' ? new Date(at).toLocaleString() : ''
        },
      },
    ],
    [conflictsBySearchResult, pseudonymMode, onShowConflicts],
  )

  const table = useDataTable<MetadataSearchItem>({
    columns,
    data: itemsQuery.data ?? [],
    getRowId: (item) => item.uid,
    load: itemsQuery.isLoading
      ? { status: 'loading' }
      : itemsQuery.isFetching
        ? { status: 'refreshing' }
        : { status: 'ready' },
    density: 'compact',
    rowActions: (item) => {
      if (item.status !== MetadataImportStatus.FAILED) {
        return <Box />
      }
      const retryDisabled = !supportsRetry || retryMutation.isPending
      const retryTooltip = !supportsRetry
        ? 'This importer does not support per-item retry'
        : 'Retry metadata import for this item'
      return (
        <Box>
          <Tooltip title={retryTooltip}>
            <span>
              <IconButton
                size="small"
                disabled={retryDisabled}
                onClick={() => retryMutation.mutate(item.uid)}
              >
                <Refresh />
              </IconButton>
            </span>
          </Tooltip>
          <Tooltip title="Remove from this view">
            <span>
              <IconButton
                size="small"
                disabled={excludeMutation.isPending}
                onClick={() => excludeMutation.mutate(item.uid)}
              >
                <Block />
              </IconButton>
            </span>
          </Tooltip>
        </Box>
      )
    },
  })

  return <DataTableView table={table} />
}

export default MetadataSearchItemsTable
