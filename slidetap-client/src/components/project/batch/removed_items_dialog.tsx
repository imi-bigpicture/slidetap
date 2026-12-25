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
  Link,
  Stack,
  Typography,
} from '@mui/material'
import { useQueries } from '@tanstack/react-query'
import type { ReactElement } from 'react'
import { useNavigate } from 'react-router-dom'
import { buildTableRequest } from 'src/components/table/get_table_items'
import { withSelectedBatch } from 'src/components/project/selected_batch'
import { usePseudonym } from 'src/contexts/pseudonym/pseudonym_context'
import { useSchemaContext } from 'src/contexts/schema/schema_context'
import type { Batch } from 'src/models/batch'
import type { Item } from 'src/models/item'
import type { Project } from 'src/models/project'
import { getDisplayIdentifier } from 'src/models/pseudonym'
import itemApi from 'src/services/api/item_api'
import { queryKeys } from 'src/services/query_keys'

/** How many items of a kind are named before the rest are counted. */
const SHOWN_PER_KIND = 8

interface RemovedItemsDialogProps {
  project: Project
  batch: Batch
  /** The step about to start, as its button names it. */
  step: string
  onConfirm: () => void
  onClose: () => void
}

/** Asks before a step after which nothing removed from the batch in Curate
 * can be put back, naming what is out by kind. Pre-process and Post-process
 * both lock what is out of the project before they start: an image restored
 * after that would be one that was never processed. What is out is kept, and
 * still shows in Curate among the deleted items. */
export default function RemovedItemsDialog({
  project,
  batch,
  step,
  onConfirm,
  onClose,
}: RemovedItemsDialogProps): ReactElement {
  const schema = useSchemaContext()
  const { pseudonymMode } = usePseudonym()
  const navigate = useNavigate()
  const itemSchemas = [
    ...Object.values(schema.samples),
    ...Object.values(schema.images),
    ...Object.values(schema.observations),
    ...Object.values(schema.annotations),
  ]
  const removedQueries = useQueries({
    queries: itemSchemas.map((itemSchema) => ({
      queryKey: [
        ...queryKeys.item.list(itemSchema.uid, project.datasetUid, batch.uid),
        'removed',
        pseudonymMode,
      ],
      queryFn: async () =>
        await itemApi.getItems<Item>(
          itemSchema.uid,
          project.datasetUid,
          batch.uid,
          buildTableRequest({}, 0, SHOWN_PER_KIND, [], [], {}, true, undefined, pseudonymMode),
        ),
      // Always asked again: what was removed may have changed since the
      // last time the dialog was open, and this is the last look before it
      // is gone.
      staleTime: 0,
    })),
  })
  const loaded = removedQueries.every((query) => query.data !== undefined)
  const failed = removedQueries.some((query) => query.isError)
  const kinds = itemSchemas
    .map((itemSchema, position) => ({
      itemSchema,
      items: removedQueries[position].data?.items ?? [],
      count: removedQueries[position].data?.count ?? 0,
    }))
    .filter((kind) => kind.count > 0)
  const total = kinds.reduce((sum, kind) => sum + kind.count, 0)

  const openInCurate = (schemaUid: string): void => {
    onClose()
    navigate(
      withSelectedBatch(
        `/project/${project.uid}/curate_batch?tab=${schemaUid}`,
        batch.uid,
      ),
    )
  }

  return (
    <Dialog open onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>{`${step} batch ${batch.name}?`}</DialogTitle>
      <DialogContent dividers>
        <Stack spacing={2.5} sx={{ pt: 1 }}>
          {failed && (
            <Alert severity="error">Could not work out what is out of the batch.</Alert>
          )}
          {!loaded && !failed && <LinearProgress />}
          {loaded && total === 0 && (
            <Typography variant="body2" color="text.secondary">
              Nothing has been removed from the batch.
            </Typography>
          )}
          {loaded && total > 0 && (
            <Alert severity="warning" variant="outlined">
              {`${total} item${total === 1 ? ' was' : 's were'} removed from the batch in Curate. After ${step.toLowerCase()} starts, ${total === 1 ? 'it' : 'they'} can no longer be restored. ${total === 1 ? 'It is' : 'They are'} kept, and still shown among the deleted items.`}
            </Alert>
          )}
          {kinds.map((kind) => (
            <Box key={kind.itemSchema.uid}>
              <Stack direction="row" spacing={1} sx={{ alignItems: 'baseline' }}>
                <Typography variant="caption" color="text.secondary">
                  {kind.itemSchema.displayName} ({kind.count})
                </Typography>
                <Link
                  component="button"
                  variant="caption"
                  underline="hover"
                  onClick={() => openInCurate(kind.itemSchema.uid)}
                >
                  Review in Curate
                </Link>
              </Stack>
              <Stack
                direction="row"
                spacing={0.5}
                useFlexGap
                sx={{ flexWrap: 'wrap', mt: 0.5 }}
              >
                {kind.items.map((item) => (
                  <Chip
                    key={item.uid}
                    size="small"
                    variant="outlined"
                    label={getDisplayIdentifier(item, pseudonymMode)}
                  />
                ))}
                {kind.count > kind.items.length && (
                  <Chip size="small" label={`+${kind.count - kind.items.length} more`} />
                )}
              </Stack>
            </Box>
          ))}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button
          variant="contained"
          disabled={!loaded || failed}
          onClick={() => {
            onClose()
            onConfirm()
          }}
        >
          {step}
        </Button>
      </DialogActions>
    </Dialog>
  )
}
