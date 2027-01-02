import StructureFrame from '../structure/StructureFrame';
import TextFilePreview from './TextFilePreview';

type StructurePreviewProps = { path: string; text: string; sha256: string; workspaceId?: string };

export default function StructurePreview(props: StructurePreviewProps) {
  return <StructureFrame {...props} source={() =>
    <TextFilePreview content={props.text.slice(0, 512 * 1024)} truncated={props.text.length > 512 * 1024}
      path={props.path} workspaceId={props.workspaceId} sha256={props.sha256}/>}
  />;
}
