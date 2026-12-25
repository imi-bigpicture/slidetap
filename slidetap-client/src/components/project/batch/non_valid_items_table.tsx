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

import { Alert, Button, Stack } from '@mui/material'
import type { ReactElement } from 'react'
import { useNavigate } from 'react-router-dom'
import { withSelectedBatch } from 'src/components/project/selected_batch'
import { BasicDataTable } from 'src/components/table/basic_data_table'
import { useSchemaContext } from 'src/contexts/schema/schema_context'
import { Action } from 'src/models/action'
import type { Batch } from 'src/models/batch'
import type { NonValidItem } from 'src/models/validation'

interface NonValidItemsTableProps {
  batch: Batch
  items: NonValidItem[]
  /** The step that can not start until they are valid, as its button names
   * it. */
  step: string
}

/** Why a step that processes images can not start: items of the batch that
 * are not valid, each to be opened in Curate and fixed. Nothing while there
 * are none. */
export default function NonValidItemsTable({
  batch,
  items,
  step,
}: NonValidItemsTableProps): ReactElement | null {
  const navigate = useNavigate()
  const rootSchema = useSchemaContext()
  if (items.length === 0) {
    return null
  }
  const curate = (itemUid?: string): void => {
    void navigate(
      withSelectedBatch(
        `/project/${batch.projectUid}/curate_batch${
          itemUid === undefined ? '' : `?openItem=${itemUid}`
        }`,
        batch.uid,
      ),
    )
  }
  const schemaName = (schemaUid: string): string =>
    (
      rootSchema.samples[schemaUid] ??
      rootSchema.images[schemaUid] ??
      rootSchema.observations[schemaUid] ??
      rootSchema.annotations[schemaUid]
    )?.displayName ?? 'Item'

  return (
    <Stack spacing={1}>
      <Alert
        severity="warning"
        action={
          <Button color="inherit" size="small" onClick={() => curate()}>
            Open Curate
          </Button>
        }
      >
        {`${items.length} item${items.length === 1 ? ' is' : 's are'} not valid. Fix ${
          items.length === 1 ? 'it' : 'them'
        } in Curate before ${step} can start.`}
      </Alert>
      <BasicDataTable<NonValidItem>
        columns={[
          {
            id: 'identifier',
            header: 'Item',
            filter: { variant: 'text' },
            accessorKey: 'identifier',
          },
          {
            id: 'type',
            header: 'Type',
            filter: { variant: 'text' },
            accessorFn: (item) => schemaName(item.schemaUid),
            grow: true,
          },
        ]}
        data={items}
        density="compact"
        actions={[{ action: Action.EDIT, onAction: (item) => curate(item.uid) }]}
      />
    </Stack>
  )
}
