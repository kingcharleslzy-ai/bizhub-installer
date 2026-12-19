import { parse, type Node, type Expression } from 'acorn'

type Row = Record<string, unknown>
const binary: Record<string, (a: any, b: any) => unknown> = {
  '&&': (a, b) => a && b, '||': (a, b) => a || b,
  '==': (a, b) => a == b, '!=': (a, b) => a != b, '===': (a, b) => a === b, '!==': (a, b) => a !== b,
  '>': (a, b) => a > b, '<': (a, b) => a < b, '>=': (a, b) => a >= b, '<=': (a, b) => a <= b,
}
// 只读语法树，绝不执行站点脚本。两侧都要识别，不能因短路跳过不支持的语法。
export function dependsOn(condition: string, doc: Row, parent = doc): boolean | undefined {
  function field(row: Row, key: string) {
    if (!Object.prototype.hasOwnProperty.call(row, key)) throw Error()
    return row[key]
  }
  function read(node: Node): any {
    const n = node as Expression
    switch (n.type) {
      case 'Literal':
        if (n.value == null || ['number', 'string', 'boolean'].includes(typeof n.value)) return n.value
        break
      case 'MemberExpression':
        if (n.object.type !== 'Identifier' || n.optional) break
        if (n.object.name !== 'doc' && n.object.name !== 'parent') break
        if (!n.computed && n.property.type === 'Identifier')
          return field(n.object.name === 'doc' ? doc : parent, n.property.name)
        break
      case 'UnaryExpression':
        if (n.operator === '!') return !read(n.argument)
        if (n.operator === '-' && n.argument.type === 'Literal' && typeof n.argument.value === 'number') return -n.argument.value
        break
      case 'LogicalExpression': case 'BinaryExpression':
        return binary[n.operator]!(read(n.left), read(n.right))
      case 'CallExpression': {
        if (n.callee.type !== 'Identifier' || n.optional) break
        const [arg, item] = n.arguments
        if (n.callee.name === 'in_list' && arg?.type === 'ArrayExpression' && item && n.arguments.length === 2)
          return arg.elements.map(e => read(e!)).includes(read(item))
        if (n.callee.name === 'cint' && arg && n.arguments.length === 1) {
          const value = read(arg)
          return typeof value === 'boolean' ? Number(value) : parseInt(String(value).replace(/^0+/, '')) || 0
        }
      }
    }
    throw Error()
  }
  try {
    if (/^[\w]+$/.test(condition)) {
      const value = field(doc, condition)
      return Array.isArray(value) ? !!value.length : !!value
    }
    if (!/^(eval:|doc\.)/.test(condition)) return
    const program = parse(condition.replace(/^eval:/, ''), { ecmaVersion: 2020 }).body
    const [statement] = program
    if (program.length === 1 && statement?.type === 'ExpressionStatement') return !!read(statement.expression)
  } catch { /* 未知条件由调用处按显隐、只读、必填分别处理。 */ }
}
